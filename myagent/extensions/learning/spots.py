"""概念 Spot 沉淀、Mem0 式 NEW/SAME 去重、预览卡确认与图谱适配（W4 · D22 / D24）。"""
import logging
import uuid
from datetime import datetime
from pathlib import Path

from ...llm import parse_json
from ...personal import cards, focus
from ...personal.memory.text import tokens
from ...personal.profile import parse_proactive_prefs
from ...personal.review_filter import filter_reviewable, is_reviewable_concept, log_rejected
from ...personal.rules import allowed, for_writing
from ...personal.vault import parse_frontmatter, render_frontmatter, safe_name
from .mastery import retention
from .misconceptions import BLOCKING, list_for_spot
from .notes import write_spot
from .prereqs import index_requires, norm, unmet_prereqs
from .questions import list_questions
from .teaching import for_recall


# 还没有任何知识点的新用户，从学习对话里替他找几个候选（D24 的门槛：宁缺毋滥）
CONCEPT_PROMPT = """从下面的学习对话里抽取用户在学的概念。

严格前置门控（宁缺毋滥，Precision >> Recall）：
1. 对话意图门控：如果这段对话主要是环境配置、工具安装、代码排障、日常琐事，或在讨论本个人助理自身的功能与配置（如审批规则、定时提醒、目录范围、早报格式），直接输出 {"concepts": []}。
2. 6 个月持久度测试：只抽取 6 个月后仍值得用户主动回忆的通用学科原理、算法、安全机制、系统设计模式或论文方法（例如 "Dual LLM"、"PII Extraction"、"compaction"、"切点"、"tool_call 配对"）。
3. 严禁抽取：环境变量与配置项（如 PA_HOME、PA_NOTES_ROOTS、LLM_API_KEY）、本地路径/文件名、命令行与包管理工具（如 conda、pip、git、cron提醒）、本助理交互功能（如“文件读取逐次审批”、“笔记工具可读范围”）、以及泛化的过程动作词（如 "Requirement Breakdown"、“任务拆解”、“排查步骤”）。

名称用简短规范的写法（中英文均可）。只输出 JSON：{"concepts": [{"name": "..."}]}"""

log = logging.getLogger("myagent.vault.spots")

SPOT_DRAFT_PROMPT = """你是 Spot沉淀 助手，要把一个概念整理成原子概念卡片（Obsidian Spot 笔记）。
要求：
1. title 必须是简短的名词或名词短语（例如“Dual LLM”、“Half-Life Regression”）。
2. definition 用 1–2 句话说清“是什么”；explanation 解释核心原理；example 给 1 个直观例子；related 列出 1–3 个相关概念名（用于 [[wikilink]]）。
3. requires：只能从 <existing> 里选，最多 3 个“学它之前必须先会”的概念（不是“相关”）；没有就给空列表。
只输出 JSON：
{"title": "...", "aliases": ["..."], "tags": ["..."], "definition": "...", "explanation": "...", "example": "...", "related": ["..."], "requires": ["..."]}"""

SPOT_DEDUP_PROMPT = """你在执行 spot去重。判断候选概念 <candidate> 与现有概念库 <existing> 是否指向同一个原子概念。
只输出 JSON：{"op": "NEW"} 或 {"op": "SAME", "target": 0}（target 必须是 <existing> 里出现的编号）。"""


async def dedup_spot(llm, store, *, title: str, summary: str = "", vault_root: Path | None = None) -> dict:
    """Mem0 式两阶段去重：先精确匹配标题与 aliases，再让 LLM 在临时编号表上选 NEW / SAME。"""
    norm = title.strip().lower()
    rows = [dict(r) for r in store.db.execute("SELECT id, title, path FROM spots")]
    for r in rows:
        if r["title"].strip().lower() == norm:
            return {"op": "SAME", "target_id": r["id"], "target_title": r["title"], "path": r["path"]}
        if vault_root and r["path"]:
            fp = Path(vault_root) / r["path"]
            if fp.is_file():
                meta, _ = parse_frontmatter(fp.read_text(encoding="utf-8", errors="replace"))
                aliases = meta.get("aliases") if isinstance(meta.get("aliases"), list) else []
                if any(str(a).strip().lower() == norm for a in aliases):
                    return {"op": "SAME", "target_id": r["id"], "target_title": r["title"], "path": r["path"]}

    if not rows or llm is None:
        return {"op": "NEW", "target_id": None, "target_title": title, "path": None}

    existing_desc = "\n".join(f"{i}: {r['title']}" for i, r in enumerate(rows[:20]))
    raw = await llm.complete(
        [
            {"role": "system", "content": SPOT_DEDUP_PROMPT},
            {"role": "user", "content": f"<existing>\n{existing_desc}\n</existing>\n\n<candidate>\n{title}\n{summary[:300]}\n</candidate>"},
        ],
        json_mode=True,
    )
    data = parse_json(raw)
    if str(data.get("op", "NEW")).upper() == "SAME":
        try:
            idx = int(data.get("target"))
            if 0 <= idx < min(len(rows), 20):
                hit = rows[idx]
                return {"op": "SAME", "target_id": hit["id"], "target_title": hit["title"], "path": hit["path"]}
        except (TypeError, ValueError):
            pass
    return {"op": "NEW", "target_id": None, "target_title": title, "path": None}


def render_spot_markdown(spot_id: str, draft: dict, today_str: str) -> str:
    meta = {
        "id": spot_id,
        "aliases": draft.get("aliases") or [],
        "tags": draft.get("tags") or [],
        "created": today_str,
        "source": draft.get("source") or "chat",
    }
    if draft.get("requires"):      # D66：先修写进 frontmatter，Obsidian 里可见可改
        meta["requires"] = [f"[[{t}]]" for t in draft["requires"]]
    related_lines = "\n".join(f"- [[{r}]]" for r in (draft.get("related") or []) if str(r).strip()) or "- （待补充）"
    body = (
        f"# {draft['title']}\n\n"
        f"## 定义\n{draft['definition']}\n\n"
        f"## 原理与解释\n{draft['explanation']}\n\n"
        f"## 例子\n{draft['example']}\n\n"
        f"## 相关概念\n{related_lines}\n"
    )
    return render_frontmatter(meta, body)


async def propose_spot(
    llm,
    store,
    clock,
    *,
    concept: str,
    context_text: str = "",
    source: str = "command:/沉淀",
    vault_root: Path | None = None,
) -> dict:
    """生成 Spot 草稿、执行 NEW/SAME 去重并暂存预览卡（未确认前绝不落盘）。"""
    # 写时校验前置：脏概念连预览卡都不生成，省得用户点了“接受写入”才发现写不进去。
    if not is_reviewable_concept(concept):
        log_rejected(concept, where="propose_spot", logger=log)
        return {"rejected": True, "reason": "not_reviewable", "title": str(concept or "")}
    # D66：同一次调用顺带从已有 spot 里选先修，不加模型调用
    existing = [r["title"] for r in store.db.execute("SELECT title FROM spots WHERE path IS NOT NULL ORDER BY importance DESC LIMIT 80")]
    existing_desc = "\n".join("- " + t for t in existing) or "（无）"
    user_msg = (f"概念：{concept}\n补充上下文：{context_text[:1500] or '（无）'}\n"
                f"<existing>\n{existing_desc}\n</existing>")
    raw = await llm.complete(
        [{"role": "system", "content": SPOT_DRAFT_PROMPT + for_writing(store, "notes")}, {"role": "user", "content": user_msg}],
        json_mode=True,
    )
    data = parse_json(raw)
    title = safe_name(str(data.get("title") or concept), "Concept")
    # LLM 改写后的标题同样要过校验（概念干净但标题被“规范化”成 conda 这类工具名也很常见）
    if not is_reviewable_concept(title):
        log_rejected(title, where="propose_spot_title", logger=log)
        return {"rejected": True, "reason": "not_reviewable", "title": title}
    definition = str(data.get("definition") or f"{title} 是一个核心学习概念。").strip()
    explanation = str(data.get("explanation") or definition).strip()
    example = str(data.get("example") or "（待补充具体示例）").strip()
    aliases = [str(x).strip() for x in (data.get("aliases") or []) if str(x).strip()]
    tags = [str(x).strip() for x in (data.get("tags") or []) if str(x).strip()]
    related = [str(x).strip() for x in (data.get("related") or []) if str(x).strip()]
    by_norm = {norm(t): t for t in existing}
    requires = list(dict.fromkeys(by_norm[norm(x)] for x in (data.get("requires") or [])
                                  if norm(x) in by_norm and norm(x) != norm(title)))[:3]

    # D77 ③：沉淀的就是路径里的某一步时，模型换了个标题也要认回原来那一步，否则那一步永远没有笔记
    row = store.db.execute("SELECT id, title FROM spots WHERE path IS NULL AND lower(title) IN (lower(?), lower(?))",
                           (concept.strip(), title)).fetchone()
    dedup = {"op": "SAME", "target_id": row["id"], "target_title": row["title"], "path": None} if row else \
        await dedup_spot(llm, store, title=title, summary=definition, vault_root=vault_root)
    if dedup["op"] == "SAME" and not dedup["path"]:      # D77 ③：命中的是还没有笔记的占位知识点 → 新写一份，沿用它的 id 和名字
        if norm(title) != norm(dedup["target_title"]):
            aliases = list(dict.fromkeys([title, *aliases]))
        title, held = dedup["target_title"], dedup["target_id"]
        dedup = {**dedup, "op": "NEW"}
    else:
        held = None
    spot_id = held or dedup["target_id"] or f"spot-{uuid.uuid4().hex[:8]}"
    preview_id = f"spv-{uuid.uuid4().hex[:8]}"
    today_str = clock.now().strftime("%Y-%m-%d")

    draft_fields = {
        "title": dedup["target_title"] if dedup["op"] == "SAME" else title,
        "aliases": aliases,
        "tags": tags,
        "definition": definition,
        "explanation": explanation,
        "example": example,
        "related": related,
        "requires": requires if dedup["op"] == "NEW" else [],   # SAME 只追加补充笔记，不动原 frontmatter
        "source": source,
    }
    markdown = render_spot_markdown(spot_id, draft_fields, today_str)
    payload = {
        "preview_id": preview_id,
        "preview_type": "spot",
        "op": dedup["op"],
        "spot_id": spot_id,
        "title": draft_fields["title"],
        "rel_path": dedup.get("path") or f"Spots/{safe_name(draft_fields['title'], 'Concept')}.md",
        "markdown": markdown,
        "requires": draft_fields["requires"],
        "status": "pending",
    }
    store.kv_set(f"vault_preview:{preview_id}", payload)
    req_line = ("\n\n**先修**：" + "、".join(f"[[{t}]]" for t in draft_fields["requires"])
                + "（确认即写入 requires）") if draft_fields["requires"] else ""
    return {**payload, "card": cards.preview(
        f"Spot 沉淀预览（{dedup['op']}）：{draft_fields['title']}", f"**目标路径**：`{payload['rel_path']}`\n\n{definition}{req_line}",
        "vault_preview", preview_id, "接受写入")}


def commit_spot_preview(
    vault_root: Path,
    store,
    clock,
    preview_id: str,
    *,
    edited_body: str | None = None,
) -> dict:
    """用户确认预览卡后，把 Spot 写入 Spots/ 并立即注册为 h=1d 待复习概念。"""
    key = f"vault_preview:{preview_id}"
    draft = store.kv_get(key)
    if not draft or draft.get("preview_type") != "spot":
        raise ValueError(f"找不到待确认的 Spot 预览: {preview_id}")
    if draft.get("status") == "discarded":
        return {"written": False, "reason": "discarded"}

    # 写时校验：预览卡可能是旧版本代码留下的脏草稿（或标题被手改），落盘前再挡一次。
    if not is_reviewable_concept(draft.get("title", "")):
        log_rejected(draft.get("title", ""), where="commit_spot_preview", logger=log)
        draft["status"] = "discarded"  # 直接作废，不留一张永远写不进去的卡
        store.kv_set(key, draft)
        return {"written": False, "reason": "not_reviewable", "title": draft.get("title", "")}

    content = edited_body if edited_body is not None else draft["markdown"]
    rel_path = draft["rel_path"]
    if draft["op"] == "SAME":
        target_file = Path(vault_root) / rel_path
        if target_file.is_file():
            existing = target_file.read_text(encoding="utf-8", errors="replace")
            content = existing.rstrip() + f"\n\n## 补充笔记（{clock.now():%Y-%m-%d}）\n" + content.split("---", 2)[-1].strip() + "\n"

    if draft["op"] == "NEW":          # 出预览之后才确认的路径可能刚建了同名占位：写到占位的 id 上，别变成两份
        held = store.db.execute("SELECT id FROM spots WHERE path IS NULL AND lower(title) = lower(?)", (draft["title"],)).fetchone()
        if held and held["id"] != draft["spot_id"]:
            content = content.replace(draft["spot_id"], held["id"])
            draft["spot_id"] = held["id"]
    res = write_spot(vault_root, store, clock, rel_path, content, note_id=draft["spot_id"], title=draft["title"])
    if res["written"]:
        draft["status"] = "committed"
        store.kv_set(key, draft)
        if draft.get("requires") and draft["op"] == "NEW":
            index_requires(store, clock, draft["spot_id"], draft["requires"])
        # 晋升为正式 Spot 后，从候选收件箱移除
        cands = store.kv_get("pending_spot_candidates", []) or []
        norm = str(draft.get("title") or "").strip().lower()
        store.kv_set("pending_spot_candidates", [c for c in cands if str(c).strip().lower() != norm])
        store.kv_set("dismissed_concepts", [c for c in store.kv_get("dismissed_concepts", []) or [] if str(c).strip().lower() != norm])
    return res


def recall_spots_block(store, clock, query: str, *, k: int = 2, hinted: set | None = None, unlisted=lambda session: []) -> str:
    """before_run 钩子调用：纯代码检索命中当前问题的 Top-k spots（带 level、R 和未决疑问）。

    D68：附上 active / repairing 的误解（suspected 还没确认，不进召回块）；
    D66：附上没达标的 curated 先修（最多 2 个）。hinted 是这个会话里已经提示过先修的 spot，同一个只提一次。
    D96：用户说过管用或没用的讲法也带上；unlisted 见 MemoryManager.unlisted。"""
    rows = filter_reviewable([dict(r) for r in store.db.execute("SELECT * FROM spots")])
    if not rows or not query.strip():
        return ""
    q_low = query.lower()
    q_toks = set(tokens(query))
    now = clock.time()
    scored: list[tuple[float, dict, float]] = []
    for sp in rows:
        title = str(sp["title"] or "")
        t_low = title.lower()
        t_toks = set(tokens(title))
        score = 0.0
        if t_low and t_low in q_low:
            score += 5.0
        if q_toks and t_toks:
            score += 2.0 * len(q_toks & t_toks)
        if score > 0:
            r_val = retention(sp["half_life_days"], sp["last_review"], now)
            scored.append((score, sp, r_val))
    if not scored:
        return ""
    scored.sort(key=lambda x: x[0], reverse=True)
    lines = ["<recalled_spots>"]
    for _, sp, r_val in scored[:k]:
        qs = list_questions(store, spot_id=sp["id"], status="open")
        q_hint = f" · 未决疑问：{qs[0]['text']}" if qs else ""
        lines.append(
            f"- [[{sp['title']}]] (id={sp['id']}, level={sp['level']}, R={r_val:.2f}, h={sp['half_life_days']:.1f}d)"
            + ("" if sp["path"] else "（学习路径里的步骤，还没有笔记）") + q_hint
        )
        for m in list_for_spot(store, sp["id"], BLOCKING)[:2]:
            day = datetime.fromtimestamp(m["created_at"], clock.now().tzinfo).strftime("%m-%d")
            lines.append(f"  - 误解：用户曾认为“{m['text']}”（{day}）——相关时顺带纠正")
        lines += for_recall(store, sp["id"], unlisted)
        if hinted is not None and sp["id"] not in hinted:
            unmet = unmet_prereqs(store, clock, sp["id"])
            if unmet:
                hinted.add(sp["id"])
                lines.append("  - 先修未达标：" + "、".join(f"[[{u['title']}]]（level {u['level']}）" for u in unmet)
                             + "——先回答用户的问题，可以顺带补一句先修，不要反问或拦着")
    lines.append("</recalled_spots>")
    return "\n".join(lines)


def list_spot_candidates(store) -> list[str]:
    """候选概念：收件箱 + 学习路径里已经学会（level ≥ 2）、还没写成笔记的占位知识点（D77 ④）。用户定了不要推荐的不列（D89）。"""
    out = _inbox(store)
    seen = {x.lower() for x in out} | {str(x).strip().lower() for x in store.kv_get("dismissed_concepts", []) or []}
    return allowed(store, "review", out + [r["title"] for r in store.db.execute(
        "SELECT title FROM spots WHERE path IS NULL AND level >= 2 ORDER BY last_seen DESC") if r["title"].lower() not in seen], name=str)


def _inbox(store) -> list[str]:
    """待确认的候选概念收件箱（Review Inbox）：剔除脏概念、已沉淀 Spot 与已忽略词。"""
    raw = store.kv_get("pending_spot_candidates", []) or []
    existing = {str(r["title"]).strip().lower() for r in store.db.execute("SELECT title FROM spots WHERE path IS NOT NULL")}
    dismissed = {str(x).strip().lower() for x in (store.kv_get("dismissed_concepts", []) or []) if str(x).strip()}
    out: list[str] = []
    seen: set[str] = set()
    for name in raw:
        s = str(name or "").strip()
        low = s.lower()
        if not s or low in seen or low in existing or low in dismissed:
            continue
        if not is_reviewable_concept(s):
            continue
        out.append(s)
        seen.add(low)
    return out


async def discover_candidates(llm, store, text: str) -> list[str]:
    """会话归档后调用：只进候选箱，用户 /沉淀 确认了才成为知识点。已经有知识点的用户不用猜，直接跳过。"""
    if store.db.execute("SELECT 1 FROM spots WHERE path IS NOT NULL LIMIT 1").fetchone():
        return []
    raw = await llm.complete([{"role": "system", "content": CONCEPT_PROMPT},
                              {"role": "user", "content": _domain_anchor(store) + text[:12000]}], json_mode=True)
    names = []
    for c in parse_json(raw).get("concepts") or []:
        name = str((c.get("name") if isinstance(c, dict) else c) or "").strip()
        if not is_reviewable_concept(name):
            log_rejected(name, where="discover_candidates", logger=log)
        else:
            names.append(name)
    return push_spot_candidates(store, names) if names else []


def _domain_anchor(store) -> str:
    """用户关注的方向和近期重心，引导抽取聚焦到他在学的学科。"""
    value = lambda label: ((store.block(label) or {}).get("value") or "").strip()
    topics = parse_proactive_prefs(value("proactive_prefs")).get("focus_topics") or []
    lately = "；".join(x.strip() for x in focus.active_text(store).splitlines() if x.strip())[:240]
    parts = (["关注学科方向：" + "、".join(topics[:8])] if topics else []) + (["近期学习重心：" + lately] if lately else [])
    return "<domain_focus>\n" + "\n".join(parts) + "\n</domain_focus>\n\n" if parts else ""


def push_spot_candidates(store, names: list[str], *, limit: int = 5) -> list[str]:
    """把后台抽取的干净概念送进候选收件箱（绝不直接写进 spots 复习池）。"""
    cur = _inbox(store)
    existing = {str(r["title"]).strip().lower() for r in store.db.execute("SELECT title FROM spots WHERE path IS NOT NULL")}
    dismissed = {str(x).strip().lower() for x in (store.kv_get("dismissed_concepts", []) or []) if str(x).strip()}
    seen = {x.lower() for x in cur}
    for name in names or ():
        s = str(name or "").strip()
        low = s.lower()
        if not s or low in seen or low in existing or low in dismissed or not is_reviewable_concept(s):
            continue
        cur.append(s)
        seen.add(low)
    trimmed = cur[-limit:]
    store.kv_set("pending_spot_candidates", trimmed)
    return trimmed


def dismiss_concept(store, name: str) -> dict:
    """把一个不需要复习的概念移出复习池和候选箱，并记为永久忽略。笔记文件不动。"""
    target = str(name or "").strip()
    if not target:
        raise ValueError("请指定要移除的概念名称。")
    low = target.lower()
    with store.db:
        removed_spots = store.db.execute("DELETE FROM spots WHERE lower(title) = ? OR lower(id) = ?", (low, low)).rowcount

    cands = store.kv_get("pending_spot_candidates", []) or []
    new_cands = [c for c in cands if str(c).strip().lower() != low]
    removed_candidate = len(new_cands) != len(cands)
    if removed_candidate:
        store.kv_set("pending_spot_candidates", new_cands)

    dismissed = store.kv_get("dismissed_concepts", []) or []
    if low not in {str(x).strip().lower() for x in dismissed}:
        dismissed.append(target)
        store.kv_set("dismissed_concepts", dismissed[-200:])
    return {
        "name": target,
        "removed_spots": removed_spots,
        "removed_candidate": removed_candidate,
    }


def format_pool(store) -> str:
    """/沉淀 list：复习池里有什么、哪些候选还没确认。"""
    spots = [f"- {r['title']}（level={r['level']}）" + ("" if r["path"] else " [学习路径里的步骤，还没有笔记]")
             for r in store.db.execute("SELECT title, level, path FROM spots ORDER BY title")]
    cands = list_spot_candidates(store)
    return "\n".join(["**正式复习池（已确认的知识点）**", *(spots or ["- （空，用 `/沉淀 <概念>` 加入）"]),
                      "\n**候选概念（确认后才进入复习池）**", "- " + (" · ".join(cands) if cands else "（空）"),
                      "\n不想复习哪个：`/沉淀 rm <名称>` 移出并永久忽略"])


def describe(store, clock, name: str = "") -> str:
    """kg_query：不带名字给掌握度概览，带名字给这个知识点的状态、关联和疑问。"""
    now = clock.time()
    if not name:
        rows = [{**dict(r), "r": retention(r["half_life_days"], r["last_review"], now)} for r in store.db.execute("SELECT * FROM spots")]
        items = sorted(filter_reviewable(rows), key=lambda x: (round(x["r"], 3), x["level"]))[:8]
        if not items:
            return "知识库还是空的，用 /沉淀 <概念> 存第一个知识点。"
        return "\n".join(["Spot 掌握度概览（按保留率升序）："] + [
            f"- {s['title']}（level={s['level']}, R={s['r']:.2f}, h={s['half_life_days']:.1f}d）" for s in items])
    sp = store.db.execute("SELECT * FROM spots WHERE lower(title) = lower(?) OR id = ?", (name.strip(), name.strip())).fetchone()
    if not sp:
        return f"Spot 库里没有概念 {name}。"
    lines = [f"{sp['title']}（{sp['id']}）：level={sp['level']}，R={retention(sp['half_life_days'], sp['last_review'], now):.2f}，"
             f"半衰期={sp['half_life_days']:.1f}天，路径={sp['path'] or '还没有笔记（学习路径里的步骤，学会后 /沉淀）'}"]
    lines += [f"- [[{r['dst_title']}]]{'' if r['dst_id'] else '（悬空）'}"
              for r in store.db.execute("SELECT dst_title, dst_id FROM links WHERE src_id = ?", (sp["id"],))]
    return "\n".join(lines + [f"- [未决疑问] {q['text']}" for q in list_questions(store, spot_id=sp["id"], status="open")])
