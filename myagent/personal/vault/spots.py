"""概念 Spot 沉淀、Mem0 式 NEW/SAME 去重、预览卡确认与图谱适配（W4 · D22 / D24）。"""
import logging
import re
import uuid
from datetime import datetime
from pathlib import Path

from ...llm import parse_json
from ..memory.graph import ConceptGraph
from ..memory.text import tokens
from ..review_filter import filter_reviewable, is_reviewable_concept, log_rejected
from .index import parse_frontmatter, render_frontmatter, safe_write_vault_file
from .mastery import TARGET_R, compute_spot_importances, retention
from .misconceptions import BLOCKING, list_for_spot
from .prereqs import index_requires, norm, unmet_prereqs
from .questions import list_questions

_INVALID_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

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


def _safe_title(name: str) -> str:
    return _INVALID_NAME.sub("_", " ".join(name.split())).strip(". ")[:80] or "Concept"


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


def _render_spot_markdown(spot_id: str, draft: dict, today_str: str) -> str:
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
        [{"role": "system", "content": SPOT_DRAFT_PROMPT}, {"role": "user", "content": user_msg}],
        json_mode=True,
    )
    data = parse_json(raw)
    title = _safe_title(str(data.get("title") or concept))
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
    markdown = _render_spot_markdown(spot_id, draft_fields, today_str)
    payload = {
        "preview_id": preview_id,
        "preview_type": "spot",
        "op": dedup["op"],
        "spot_id": spot_id,
        "title": draft_fields["title"],
        "rel_path": dedup.get("path") or f"Spots/{_safe_title(draft_fields['title'])}.md",
        "markdown": markdown,
        "requires": draft_fields["requires"],
        "status": "pending",
    }
    store.kv_set(f"vault_preview:{preview_id}", payload)
    req_line = ("\n\n**先修**：" + "、".join(f"[[{t}]]" for t in draft_fields["requires"])
                + "（确认即写入 requires）") if draft_fields["requires"] else ""
    card = {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": f"Spot 沉淀预览（{dedup['op']}）：{draft_fields['title']}"}},
        "elements": [
            {"tag": "markdown", "content": f"**目标路径**：`{payload['rel_path']}`\n\n{definition}{req_line}"},
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "接受写入"},
                        "type": "primary",
                        "value": {"kind": "vault_preview", "preview_id": preview_id, "action": "accept"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "丢弃"},
                        "type": "default",
                        "value": {"kind": "vault_preview", "preview_id": preview_id, "action": "discard"},
                    },
                ],
            },
        ],
    }
    return {**payload, "card": card}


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
    res = safe_write_vault_file(
        vault_root, store, rel_path, content,
        note_id=draft["spot_id"], kind="spot", title=draft["title"], clock=clock,
    )
    if res["written"]:
        draft["status"] = "committed"
        store.kv_set(key, draft)
        if draft.get("requires") and draft["op"] == "NEW":
            index_requires(store, clock, draft["spot_id"], draft["requires"])
        # 晋升为正式 Spot 后，从候选收件箱移除
        cands = store.kv_get("pending_spot_candidates", []) or []
        norm = str(draft.get("title") or "").strip().lower()
        store.kv_set("pending_spot_candidates", [c for c in cands if str(c).strip().lower() != norm])
    return res


def discard_preview(store, preview_id: str) -> bool:
    key = f"vault_preview:{preview_id}"
    draft = store.kv_get(key)
    if not draft:
        return False
    draft["status"] = "discarded"
    store.kv_set(key, draft)
    return True


def recall_spots_block(store, clock, query: str, *, k: int = 2, hinted: set | None = None) -> str:
    """before_run 钩子调用：纯代码检索命中当前问题的 Top-k spots（带 level、R 和未决疑问）。

    D68：附上 active / repairing 的误解（suspected 还没确认，不进召回块）；
    D66：附上没达标的 curated 先修（最多 2 个）。hinted 是这个会话里已经提示过先修的 spot，同一个只提一次。"""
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
        if hinted is not None and sp["id"] not in hinted:
            unmet = unmet_prereqs(store, clock, sp["id"])
            if unmet:
                hinted.add(sp["id"])
                lines.append("  - 先修未达标：" + "、".join(f"[[{u['title']}]]（level {u['level']}）" for u in unmet)
                             + "——先回答用户的问题，可以顺带补一句先修，不要反问或拦着")
    lines.append("</recalled_spots>")
    return "\n".join(lines)


def list_spot_candidates(store) -> list[str]:
    """候选概念：收件箱 + 学习路径里已经学会（level ≥ 2）、还没写成笔记的占位知识点（D77 ④）。"""
    out = _inbox(store)
    seen = {x.lower() for x in out} | {str(x).strip().lower() for x in store.kv_get("dismissed_concepts", []) or []}
    return out + [r["title"] for r in store.db.execute(
        "SELECT title FROM spots WHERE path IS NULL AND level >= 2 ORDER BY last_seen DESC") if r["title"].lower() not in seen]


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
    """手工将某个不需要复习的概念彻底踢出复习池、旧概念表与候选箱，并记为永久忽略。"""
    target = str(name or "").strip()
    if not target:
        raise ValueError("请指定要移除的概念名称。")
    low = target.lower()
    removed_spots = 0
    removed_concepts = 0
    with store.db:
        sp_rows = store.db.execute(
            "SELECT id, title FROM spots WHERE lower(title) = ? OR lower(id) = ?", (low, low)
        ).fetchall()
        for r in sp_rows:
            store.db.execute("DELETE FROM spots WHERE id = ?", (r["id"],))
            removed_spots += 1
        c_rows = store.db.execute("SELECT id, name FROM concepts WHERE lower(name) = ?", (low,)).fetchall()
        for r in c_rows:
            store.db.execute("DELETE FROM concept_edges WHERE src = ? OR dst = ?", (r["id"], r["id"]))
            store.db.execute("DELETE FROM concepts WHERE id = ?", (r["id"],))
            removed_concepts += 1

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
        "removed_concepts": removed_concepts,
        "removed_candidate": removed_candidate,
    }


def prune_dirty_concepts(store, *, apply: bool = False) -> dict:
    """扫描并按需清理历史库里命中 review_filter 的脏 concepts / spots 索引行（不动 Vault 文件）。"""
    from ..review_filter import rejection_reason

    dirty_concepts = [
        {"id": r["id"], "name": r["name"], "reason": rejection_reason(r["name"])}
        for r in store.db.execute("SELECT id, name FROM concepts ORDER BY id")
        if not is_reviewable_concept(r["name"])
    ]
    dirty_spots = [
        {"id": r["id"], "title": r["title"], "reason": rejection_reason(r["title"])}
        for r in store.db.execute("SELECT id, title FROM spots ORDER BY id")
        if not is_reviewable_concept(r["title"])
    ]
    if apply and (dirty_concepts or dirty_spots):
        with store.db:
            for c in dirty_concepts:
                store.db.execute("DELETE FROM concept_edges WHERE src = ? OR dst = ?", (c["id"], c["id"]))
                store.db.execute("DELETE FROM concepts WHERE id = ?", (c["id"],))
            for s in dirty_spots:
                store.db.execute("DELETE FROM spots WHERE id = ?", (s["id"],))
        store.kv_set("pending_spot_candidates", _inbox(store))
    return {"applied": bool(apply), "dirty_concepts": dirty_concepts, "dirty_spots": dirty_spots}


def format_graph_inventory(store) -> str:
    """展示当前正式复习池（spots）、候选收件箱与旧 concepts 表，方便人工巡检和清理。"""
    from ..review_filter import rejection_reason

    spots = [dict(r) for r in store.db.execute("SELECT id, title, level, path FROM spots ORDER BY title")]
    cands = list_spot_candidates(store)
    legacy = [dict(r) for r in store.db.execute("SELECT name, mastery FROM concepts ORDER BY mastery ASC")]
    lines: list[str] = ["**正式复习池（Spots，已确认准入）**"]
    if spots:
        for s in spots:
            tag = f" [待清理:{rejection_reason(s['title'])}]" if not is_reviewable_concept(s["title"]) else ""
            tag += "" if s["path"] else " [学习路径里的步骤，还没有笔记]"
            lines.append(f"- {s['title']}（level={s['level']}）{tag}")
    else:
        lines.append("- （空，使用 `/沉淀 <概念>` 将真正想学的知识点加入复习池）")

    lines.append("\n**候选收件箱（Review Inbox，确认后才进入复习池）**")
    lines.append("- " + " · ".join(cands) if cands else "- （空）")

    lines.append(f"\n**历史自动抽取图谱（concepts，仅作查询，不直接进入每日复习，共 {len(legacy)} 条）**")
    if legacy:
        for c in legacy[:30]:
            reason = rejection_reason(c["name"])
            tag = f" [脏:{reason}]" if reason else ""
            lines.append(f"- {c['name']}（mastery={c['mastery']:.2f}）{tag}")
        if len(legacy) > 30:
            lines.append(f"- … 其余 {len(legacy) - 30} 条已省略")
    else:
        lines.append("- （空）")
    lines.append("\n操作：`/graph prune` 预览可清理脏条目 · `/graph prune --apply` 执行清理 · `/graph rm <名称>` 手工剔除并永久忽略")
    return "\n".join(lines)


class SpotGraphAdapter:
    """用 Spot 知识库替换第一阶段 ConceptGraph，同时在 spots 为空时平滑兼容旧 concepts 查询。"""

    def __init__(self, store, llm, clock):
        self.store, self.llm, self.clock = store, llm, clock
        self.legacy = ConceptGraph(store, llm, clock)

    def _has_spots(self) -> bool:
        return self.store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] > 0

    async def ingest(self, text: str, evidence: list[int], *, allow_signal: bool = True):
        # 后台抽取只写入旧图谱/候选收件箱，绝不静默直接写入 spots 复习池
        if not self.store.db.execute("SELECT 1 FROM spots WHERE path IS NOT NULL LIMIT 1").fetchone():
            accepted = await self.legacy.ingest(text, evidence, allow_signal=allow_signal)
            if accepted:
                push_spot_candidates(self.store, accepted)

    def nodes(self) -> list[dict]:
        if not self._has_spots():
            return self.legacy.nodes()
        now = self.clock.time()
        out = []
        for r in self.store.db.execute("SELECT * FROM spots ORDER BY importance DESC, level ASC"):
            d = dict(r)
            d["retention"] = round(retention(d["half_life_days"], d["last_review"], now), 3)
            out.append(d)
        return out

    def edges(self) -> list[dict]:
        if not self._has_spots():
            return self.legacy.edges()
        sql = (
            "SELECT COALESCE(n1.title, l.src_id) AS src, l.dst_title AS dst, l.dst_id"
            " FROM links l LEFT JOIN notes n1 ON n1.note_id = l.src_id"
        )
        return [dict(r) for r in self.store.db.execute(sql)]

    def weak_and_stale(self, *, below: float = 0.4, days: int = 5) -> list[dict]:
        if not self._has_spots():
            return self.legacy.weak_and_stale(below=below, days=days)
        now = self.clock.time()
        out = []
        for sp in filter_reviewable(self.nodes()):
            if sp["path"] is None and sp["last_review"] is None:       # 路径里还没练过的占位（D77）
                continue
            if (sp["due"] is not None and float(sp["due"]) <= now) or sp["retention"] <= TARGET_R:
                out.append(sp)
        return out[:5]

    def describe(self, name: str = "") -> str:
        if not self._has_spots():
            return self.legacy.describe(name)
        if not name:
            items = sorted(filter_reviewable(self.nodes()), key=lambda x: (x["retention"], x["level"]))[:8]
            lines = ["Spot 掌握度概览（按保留率升序）："]
            for s in items:
                lines.append(f"- {s['title']}（level={s['level']}, R={s['retention']:.2f}, h={s['half_life_days']:.1f}d）")
            return "\n".join(lines)
        row = self.store.db.execute(
            "SELECT * FROM spots WHERE lower(title) = lower(?) OR id = ?", (name.strip(), name.strip())
        ).fetchone()
        if not row:
            return f"Spot 库里没有概念 {name}。"
        sp = dict(row)
        r_val = retention(sp["half_life_days"], sp["last_review"], self.clock.time())
        if sp["path"] is None:
            sp["path"] = "还没有笔记（学习路径里的步骤，学会后 /沉淀）"
        lines = [
            f"{sp['title']}（{sp['id']}）：level={sp['level']}，R={r_val:.2f}，半衰期={sp['half_life_days']:.1f}天，路径={sp['path']}"
        ]
        for l_row in self.store.db.execute("SELECT dst_title, dst_id FROM links WHERE src_id = ?", (sp["id"],)):
            status = "" if l_row["dst_id"] else "（悬空）"
            lines.append(f"- [[{l_row['dst_title']}]]{status}")
        for q in list_questions(self.store, spot_id=sp["id"], status="open"):
            lines.append(f"- [未决疑问] {q['text']}")
        return "\n".join(lines)
