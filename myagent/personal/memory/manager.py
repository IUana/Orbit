"""MemoryManager：四层记忆的门面。Gateway 只和它打交道。

读路径（每个 run 开头，before_run 钩子）：
    当前时间 + top-k 召回 → 拼成 <context> 块，写进这一条 user 消息（跟着会话日志走，system prompt 不变）
写路径（全部在后台，不拖慢回复）：
    run 结束      → Facts 抽取（只读用户原话，按游标增量处理）
    会话重置      → Episodes + 概念图谱
    重要度累计到阈值 / 每晚（新内容够多才跑）/ 手动 /reflect → Reflections
后台任务串行执行（一把锁），任何失败只记日志，不影响对话。
"""
import asyncio
import logging
from pathlib import Path

from ...tools import Tool, ToolError, params
from ..clock import fmt_time
from ..vault.mastery import extract_spot_evidence_from_turns, record_mastery_event
from ..vault.playbooks import detect_review_candidate, record_playbook_use
from ..vault.spots import SpotGraphAdapter, recall_spots_block
from .core import DEFAULT_BLOCKS, make_core_tools, render_core, render_side_profile
from .dream import generate_dream_proposal, get_pending_dream
from .episodes import build_episodes
from .facts import extract_facts, source_of
from .reflect import new_memories, reflect
from .retrieve import Retriever, render_by_side, render_hits
from .scope import GLOBAL, normalize, space_of_tools

# 记账的那一轮不做 facts 抽取（不变量 11：账目不是记忆）
NO_EXTRACT_TOOLS = {"ledger_add"}


def _called_tools(events) -> set[str]:
    names = set()
    for e in events:
        m = e.get("message") or {}
        if e.get("type") == "message" and m.get("role") == "assistant":
            names.update((c.get("function") or {}).get("name") for c in m.get("tool_calls") or [])
    return names

log = logging.getLogger("myagent.memory")


class MemoryManager:
    def __init__(self, store, embedder, llm, clock, *, mode="update", recall_k=8, min_relevance=0.3,
                 reflect_threshold=150.0, nightly_reflect_min=60.0, recall_reflection_cap=2, layers=("fact", "episode", "reflection"), weights=None, graph=True,
                 vault_root: Path | None = None, tracer=None):
        self.store, self.embedder, self.llm, self.clock = store, embedder, llm, clock
        self.vault_root = Path(vault_root) if vault_root else None
        self.tracer = tracer
        self.retriever = Retriever(store, embedder, clock, weights)
        self.graph = SpotGraphAdapter(store, llm, clock)
        self.mode, self.recall_k, self.min_relevance = mode, recall_k, min_relevance
        self.reflect_threshold, self.layers = reflect_threshold, tuple(layers)
        # 夜间兜底的最低门槛：之前是 >0 就跑，结果每天都反思、每次 9 条（2026-12-07 排查）
        self.nightly_reflect_min = nightly_reflect_min
        # 每次召回最多放几条反思：反思重要度高，不设上限会把精确的事实挤出召回位
        self.recall_reflection_cap = recall_reflection_cap
        self.graph_enabled = graph          # 评测时关掉：LongMemEval 用不到概念图谱，每段会话能省一次调用
        self.lock = asyncio.Lock()
        self.tasks: set[asyncio.Task] = set()
        # 召回分不分学习 / 生活两边（D79）。Gateway 打开；评测和离线脚本默认不分，和以前的结果可比
        self.by_side = False
        self.last_lead: str | None = None          # 最近一句话以哪边为主：study / life / both / None
        # 当前主会话文件名，Gateway 挂上去：先修提示“同一会话同一 spot 只提一次”（D66 ⑥）按它记
        self.session_getter = None
        for label, value, limit, desc in DEFAULT_BLOCKS:
            store.ensure_block(label, value, limit, desc)

    # ================= 读路径 =================
    def core_prompt(self) -> str:
        return render_core(self.store.blocks())

    @property
    def recall_enabled(self) -> bool:
        """/memory off 关掉召回（D44）：隐私模式，也是评测消融开关。存在 kv 里，重启后仍然生效。"""
        return bool(self.store.kv_get("recall_enabled", True))

    async def recall(self, user_text: str) -> str:
        """before_run 钩子。召回失败也不能让对话失败：降级成只给时间。
        by_side 时每句话由代码判断主次、分名额，结果按学习 / 生活 / 通用分组，主边的画像块一起带上（D79）。"""
        head = f'<context now="{fmt_time(self.clock.now())}">'
        self.last_lead = lead = None
        if not self.recall_enabled:
            return head + "</context>"
        try:
            how = dict(k=self.recall_k, kinds=self.layers, min_relevance=self.min_relevance,
                       kind_caps={"reflection": self.recall_reflection_cap})
            if not self.layers:
                hits = []
            elif self.by_side:
                hits, lead = await self.retriever.recall(user_text, **how)
                self.last_lead = lead
            else:
                hits = await self.retriever.search(user_text, **how)
        except Exception as e:
            log.warning("recall failed: %r", e)
            hits = []
        spots_block = ""
        try:   # 知识点属于学习：明显在说生活的事就不带
            if lead != "life":
                key = f"prereq_hinted:{self.session_getter()}" if self.session_getter else None
                hinted = set(self.store.kv_get(key, []) or []) if key else None
                spots_block = recall_spots_block(self.store, self.clock, user_text, k=2, hinted=hinted)
                if key:
                    self.store.kv_set(key, sorted(hinted))
        except Exception as e:
            log.warning("spot recall failed: %r", e)
        profile = render_side_profile(self.store, lead) if self.by_side else ""
        if not hits and not spots_block and not profile:
            return head + "</context>"
        parts = [head] + ([profile] if profile else [])
        if hits:
            parts.append(
                f'<recalled_memories hint="可能相关的长期记忆，可能已过时；和用户此刻的说法冲突时以此刻为准">\n'
                f"{render_by_side(hits, lead) if self.by_side else render_hits(hits)}\n</recalled_memories>"
            )
        if spots_block:
            parts.append(spots_block)
        parts.append("</context>")
        return "\n".join(parts)

    def tools(self) -> list[Tool]:
        async def memory_search(query: str, kinds: str = "fact,episode,reflection", include_expired: bool = False,
                                k: int = 10, space: str = "") -> str:
            if not self.recall_enabled:
                raise ToolError("用户已关闭记忆召回（/memory off），现在不能检索长期记忆。")
            ks = tuple(x.strip() for x in kinds.split(",") if x.strip() in ("fact", "episode", "reflection"))
            spaces = None                   # 默认两边都查；给了 space 就只查那一边加通用（D79）
            if space.strip() and space.strip().lower() not in ("all", "全部"):
                target = normalize(space, allow_global=True)
                if target is None:
                    raise ToolError(f"space 只有：学习 / 生活（不填就是都查），没有 {space}")
                spaces = tuple({target, GLOBAL})
            hits = await self.retriever.search(query, k=k, kinds=ks or self.layers, include_expired=include_expired,
                                               spaces=spaces, via="tool")
            return (render_by_side(hits, None) if self.by_side else render_hits(hits)) or "没有找到相关记忆。"

        def kg_query(concept: str = "") -> str:
            return self.graph.describe(concept.strip())

        def spot_read(concept: str) -> str:
            row = self.store.db.execute(
                "SELECT * FROM spots WHERE lower(title) = lower(?) OR id = ?", (concept.strip(), concept.strip())
            ).fetchone()
            if not row:
                raise ToolError(f"找不到 spot: {concept}")
            record_mastery_event(self.store, self.clock, spot_id=row["id"], kind="exposure", source="tool:spot_read")
            header = self.graph.describe(row["title"])
            if self.vault_root and row["path"]:
                fp = self.vault_root / row["path"]
                if fp.is_file():
                    return header + "\n\n---\n" + fp.read_text(encoding="utf-8", errors="replace")
            return header

        def playbook_use(playbook_id: str, helpful: bool = True) -> str:
            try:
                res = record_playbook_use(self.store, playbook_id.strip(), helpful=helpful)
            except ValueError as e:
                raise ToolError(str(e))
            hint = (f"（已满足升级 Skill 条件：请告诉用户可以发送 `/skill propose {res['playbook_id']}` 生成待审批的 SKILL.md）"
                    if res["can_promote"] else "")
            return f"已记录 playbook {res['title']} 复用（uses={res['uses']}, helpful={res['helpful']}）{hint}"

        return make_core_tools(self.store) + [
            Tool("memory_search", "检索长期记忆。需要更早的细节、时间线，或问“我以前……”时用；"
                 "include_expired=true 会连已被更新/撤销的旧版本一起查（回答“以前是什么”）。"
                 "默认学习和生活两边都查；只想看一边时给 space=学习 或 生活。",
                 params(["query"], query="string", kinds="string", include_expired="boolean", k="integer",
                        space="string"),
                 memory_search, read_only=True),
            Tool("kg_query", "查询学习概念/Spot 图谱：不带参数返回掌握度最低的概念；带 concept 返回它的掌握度和关联。",
                 params([], concept="string"), kg_query, read_only=True),
            Tool("spot_read", "读取某个 Spot 笔记的详细内容和掌握度状态（只记录接触，不算复习）。",
                 params(["concept"], concept="string"), spot_read, read_only=True),
            Tool("playbook_use", "记录一次经验 Playbook 的复用与是否有用，累计达标后可升级为 Skill。",
                 params(["playbook_id"], playbook_id="string", helpful="boolean"), playbook_use),
        ]

    # ================= 写路径 =================
    def spawn(self, coro, name):
        async def guarded():
            async with self.lock:
                try:
                    if self.tracer is not None:
                        with self.tracer.span("memory", str(name)):
                            return await coro
                    return await coro
                except Exception as e:  # 记忆系统的失败不能冒泡到对话里
                    log.exception("memory task %s failed", name)
                    self.store.log("ERROR", None, None, f"{name}: {e!r}", "system")
        task = asyncio.create_task(guarded(), name=name)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def drain(self):
        """等所有后台任务做完（包括执行中新登记的）。测试、评测和退出前用。
        只等还没完成的任务：Python 3.12 起，gather 一组已完成的任务会立即返回、不让出事件循环，
        负责把任务移出集合的 done 回调就永远轮不到，写成 while self.tasks: gather(...) 会空转。"""
        while pending := [t for t in self.tasks if not t.done()]:
            await asyncio.wait(pending)

    def after_run(self, agent, start: int):
        """run_end 钩子（同步）：只登记任务。这一轮调过记账工具的话，这一轮的用户原话不做抽取。"""
        used = _called_tools(agent.session.events[start:])
        skip = start if used & NO_EXTRACT_TOOLS else None
        self.spawn(self.extract(agent.session, skip_from=skip, since=start, space=space_of_tools(used),
                                lead=self.last_lead), "facts")

    async def extract(self, session, *, skip_from: int | None = None, since: int | None = None,
                      space: str | None = None, lead: str | None = None):
        """space：since 开始的这一轮用了只属于一边的工具（差旅、测验……），这一轮的事实直接归那边（D79）。"""
        if "fact" not in self.layers:
            return
        key = f"facts_cursor:{session.path.name}"
        cursor = self.store.kv_get(key, 0)
        end = len(session.events)
        stop = max(cursor, min(skip_from, end)) if skip_from is not None else end
        turns = session.user_turns(cursor, stop)
        if turns:
            context = session.transcript(max(0, cursor - 12), cursor)[-6:]
            stats = await extract_facts(self.llm, self.store, self.retriever, self.embedder, self.clock,
                                        user_turns=turns, context=context, source=source_of(session, cursor, stop),
                                        mode=self.mode,
                                        space=space if since is not None and cursor >= since else None)
            self.bump_importance(stats["importance"])
            # 掌握度证据只从和学习沾边的话里找：明显在说生活的一轮不用多调一次模型
            if (space or lead) != "life" and self.store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] > 0:
                await extract_spot_evidence_from_turns(
                    self.llm, self.store, self.clock, user_turns=turns, source=f"session:{session.path.name}"
                )
        self.store.kv_set(key, end)  # 游标最后才推进：抽取中途失败，下次会重做这一段

    def bump_importance(self, amount: float):
        total = self.store.kv_get("importance_since_reflect", 0.0) + amount
        self.store.kv_set("importance_since_reflect", total)
        if "reflection" in self.layers and total >= self.reflect_threshold:
            self.spawn(self.reflect(), "reflection")

    async def archive(self, session):
        """会话重置时调用：先补完最后一段 facts，再生成 episodes 和概念图谱。"""
        await self.extract(session)
        transcript = session.transcript()
        if not transcript or "episode" not in self.layers:
            return
        ids = await build_episodes(self.llm, self.store, self.embedder, transcript=transcript,
                                   source={"session": session.path.name})
        imp = sum(self.store.get(i)["importance"] for i in ids)
        study = [i for i in ids if self.store.get(i)["space"] != "life"]
        if self.graph_enabled and (study or not ids):   # 整段都在说生活的会话不进概念图谱（D40 / D79）
            text = "\n".join(f"{'用户' if m['role'] == 'user' else '助手'}: {m['text'][:600]}" for m in transcript)
            await self.graph.ingest(text, study)
            candidate = detect_review_candidate(session)
            if candidate:
                cands = self.store.kv_get("pending_review_candidates", [])
                if candidate not in cands:
                    cands.append(candidate)
                    self.store.kv_set("pending_review_candidates", cands[-5:])
        self.bump_importance(imp)

    async def reflect(self, *, force: bool = False) -> list[int]:
        """只对上次反思之后的新记忆做归纳。force=True（手动 /reflect）只要有 1 条新记忆就跑。
        新内容不够时什么都不做，也不重置累加器和游标——下次攒够了再跑。"""
        since = self.store.kv_get("reflect_cursor", None)
        if since is None:   # 老库第一次升级：从最近一次反思时已经存在的记忆之后算起，别把旧材料再归纳一遍
            row = self.store.db.execute(
                "SELECT MAX(m.id) FROM memories m WHERE m.kind IN ('fact', 'episode') AND m.created_at <= "
                "(SELECT MAX(created_at) FROM memories WHERE kind = 'reflection')").fetchone()
            since = int(row[0] or 0)
        since = int(since)
        fresh = new_memories(self.store, since)
        min_new = 1 if force else 5
        if len(fresh) < min_new:
            return []
        ids = await reflect(self.llm, self.store, self.retriever, self.embedder, since_id=since, min_new=min_new)
        self.store.kv_set("reflect_cursor", max(m["id"] for m in fresh))
        self.store.kv_set("importance_since_reflect", 0.0)
        return ids

    async def dream(self, *, force: bool = False, min_new_memories: int = 3) -> dict | None:
        return await generate_dream_proposal(
            self.llm, self.store, self.clock, min_new_memories=min_new_memories, force=force, embedder=self.embedder
        )

    async def nightly(self):
        """每晚兜底：有新东西就反思一次，并静默生成待确认的画像归并提案（不半夜发消息）。"""
        if self.store.kv_get("importance_since_reflect", 0.0) >= self.nightly_reflect_min:
            await self.reflect()
        if get_pending_dream(self.store) is None:
            await self.dream(force=False, min_new_memories=3)