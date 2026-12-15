"""学习概念图谱：后台发现与查询，agent 只能通过只读工具 kg_query 查询。

防污染约束（行业 Pluckability Gate + 领域锚定）：
- CONCEPT_PROMPT 先做“对话意图门控”与“6 个月持久度测试”，环境配置、排障、助理元功能讨论直接返回空；
- 写时校验统一经 review_filter.is_reviewable_concept()；
- 已废弃旧 concepts 自动直通每日复习池，concepts 仅作历史/候选发现，真正进入每日复习必须经用户确认沉淀为 Spot。
"""
import json
import logging

from ...llm import parse_json
from ..profile import parse_proactive_prefs
from ..review_filter import filter_reviewable, is_reviewable_concept, log_rejected

log = logging.getLogger("myagent.memory.graph")

CONCEPT_PROMPT = """从下面的学习对话里抽取用户在学的概念，以及概念之间的关系。

严格前置门控（宁缺毋滥，Precision >> Recall）：
1. 对话意图门控：如果这段对话主要是环境配置、工具安装、代码排障、日常琐事，或在讨论本个人助理自身的功能与配置（如审批规则、定时提醒、目录范围、早报格式），直接输出 {{"concepts": [], "relations": []}}。
2. 6 个月持久度测试：只抽取 6 个月后仍值得用户主动回忆的通用学科原理、算法、安全机制、系统设计模式或论文方法（例如 "Dual LLM"、"PII Extraction"、"compaction"、"切点"、"tool_call 配对"）。
3. 严禁抽取：环境变量与配置项（如 PA_HOME、PA_NOTES_ROOTS、LLM_API_KEY）、本地路径/文件名、命令行与包管理工具（如 conda、pip、git、cron提醒）、本助理交互功能（如“文件读取逐次审批”、“笔记工具可读范围”）、以及泛化的过程动作词（如 "Requirement Breakdown"、“任务拆解”、“排查步骤”）。

字段规范：
- concepts：简短规范名称（中英文均可）。
  signal 是这段对话里用户对该概念的掌握信号：+1 用户自己讲清楚了或做对了；-1 用户困惑、出错或反复问；0 只是提到。
  只根据用户说的话判断 signal，助手讲得再清楚也不算用户掌握。
- relations：rel 只能是 part_of、prerequisite、related 之一。

只输出 JSON：{{"concepts": [{{"name": "...", "signal": -1}}], "relations": [{{"src": "...", "rel": "prerequisite", "dst": "..."}}]}}"""

RELS = {"part_of", "prerequisite", "related"}
STEP = 0.15


class ConceptGraph:
    def __init__(self, store, llm, clock):
        self.store, self.llm, self.clock = store, llm, clock

    def _domain_anchor(self) -> str:
        """读取用户 proactive_prefs 与 current_focus 作为领域锚点，引导抽取聚焦目标学科。"""
        parts: list[str] = []
        pref_b = self.store.block("proactive_prefs")
        if pref_b and pref_b.get("value"):
            topics = parse_proactive_prefs(pref_b["value"]).get("focus_topics") or []
            if topics:
                parts.append("关注学科方向：" + "、".join(topics[:8]))
        focus_b = self.store.block("current_focus")
        if focus_b and focus_b.get("value", "").strip():
            parts.append("近期学习重心：" + "；".join(
                ln.strip() for ln in focus_b["value"].splitlines() if ln.strip()
            )[:240])
        if not parts:
            return ""
        return "<domain_focus>\n" + "\n".join(parts) + "\n</domain_focus>\n\n"

    def _dismissed_set(self) -> set[str]:
        raw = self.store.kv_get("dismissed_concepts", []) or []
        return {str(x).strip().lower() for x in raw if str(x).strip()}

    def _node(self, name, *, where="ingest") -> int | None:
        if not is_reviewable_concept(name):
            log_rejected(name, where=where, logger=log)
            return None
        if str(name).strip().lower() in self._dismissed_set():
            log.info("跳过用户已忽略的概念：name=%r where=%s", str(name)[:120], where)
            return None
        db, now = self.store.db, self.clock.time()
        row = db.execute("SELECT id FROM concepts WHERE name = ?", (name,)).fetchone()
        if row:
            db.execute("UPDATE concepts SET last_seen = ? WHERE id = ?", (now, row["id"]))
            return row["id"]
        return db.execute("INSERT INTO concepts(name, mastery, last_seen) VALUES (?, 0.5, ?)", (name, now)).lastrowid

    async def ingest(self, text: str, evidence: list[int], *, allow_signal=True) -> list[str]:
        """抽取概念并写入 concepts 图谱，返回本批通过校验的干净概念名列表（供候选收件箱复用）。"""
        user_content = self._domain_anchor() + text[:12000]
        raw = await self.llm.complete([{"role": "system", "content": CONCEPT_PROMPT},
                                       {"role": "user", "content": user_content}], json_mode=True)
        data = parse_json(raw)
        db = self.store.db
        accepted: list[str] = []
        with db:
            for c in data.get("concepts", []):
                if not isinstance(c, dict):  # 模型偶尔把 entries 写成字符串，别让它炸掉整批
                    log.debug("跳过非对象概念条目：%r", str(c)[:80])
                    continue
                name = str(c.get("name") or "").strip()
                cid = self._node(name, where="concept")
                if cid is None:
                    continue
                if name not in accepted:
                    accepted.append(name)
                try:
                    signal = int(c.get("signal", 0)) if allow_signal else 0
                except (TypeError, ValueError):
                    signal = 0
                row = db.execute("SELECT mastery, evidence FROM concepts WHERE id = ?", (cid,)).fetchone()
                mastery = min(1.0, max(0.0, row["mastery"] + STEP * max(-1, min(1, signal))))
                ev = list(dict.fromkeys(json.loads(row["evidence"]) + evidence))[-20:]
                db.execute("UPDATE concepts SET mastery = ?, evidence = ? WHERE id = ?", (mastery, json.dumps(ev), cid))
            for r in data.get("relations", []):
                if not isinstance(r, dict):
                    log.debug("跳过非对象关系条目：%r", str(r)[:80])
                    continue
                rel = str(r.get("rel", ""))
                src, dst = str(r.get("src") or "").strip(), str(r.get("dst") or "").strip()
                if rel not in RELS or not src or not dst or src == dst:
                    continue
                bad = [n for n in (src, dst) if not is_reviewable_concept(n)]
                if bad:
                    for n in bad:
                        log_rejected(n, where="relation", logger=log)
                    continue
                dismissed = self._dismissed_set()
                if src.lower() in dismissed or dst.lower() in dismissed:
                    continue
                s, d = self._node(src), self._node(dst)
                if s is None or d is None:
                    continue
                row = db.execute("SELECT evidence FROM concept_edges WHERE src = ? AND dst = ? AND rel = ?", (s, d, rel)).fetchone()
                ev = list(dict.fromkeys((json.loads(row["evidence"]) if row else []) + evidence))[-20:]
                db.execute("INSERT OR REPLACE INTO concept_edges(src, dst, rel, evidence) VALUES (?, ?, ?, ?)",
                           (s, d, rel, json.dumps(ev)))
        return accepted

    def nodes(self) -> list[dict]:
        return [dict(r) for r in self.store.db.execute("SELECT * FROM concepts ORDER BY mastery")]

    def edges(self) -> list[dict]:
        sql = ("SELECT a.name AS src, b.name AS dst, e.rel, e.evidence FROM concept_edges e "
               "JOIN concepts a ON a.id = e.src JOIN concepts b ON b.id = e.dst")
        return [dict(r) for r in self.store.db.execute(sql)]

    def weak_and_stale(self, *, below=0.4, days=5) -> list[dict]:
        cutoff = self.clock.time() - days * 86400
        # 先查全量符合条件的行再过滤，避免历史低分脏概念占满 LIMIT 槽位
        sql = "SELECT * FROM concepts WHERE mastery < ? AND last_seen < ? ORDER BY mastery"
        return filter_reviewable([dict(r) for r in self.store.db.execute(sql, (below, cutoff))], key="name")[:5]

    def describe(self, name: str = "") -> str:
        if not name:
            weakest = filter_reviewable(self.nodes(), key="name")[:8]
            if not weakest:
                return "概念图谱还是空的。"
            return "掌握度最低的概念：\n" + "\n".join(f"- {n['name']}（{n['mastery']:.2f}）" for n in weakest)
        row = self.store.db.execute("SELECT * FROM concepts WHERE name = ?", (name,)).fetchone()
        if not row:
            return f"图谱里没有概念 {name}。"
        lines = [f"{row['name']}：掌握度 {row['mastery']:.2f}，证据 episode {json.loads(row['evidence'])}"]
        for e in self.edges():
            if name in (e["src"], e["dst"]):
                lines.append(f"- {e['src']} --{e['rel']}--> {e['dst']}")
        return "\n".join(lines)
