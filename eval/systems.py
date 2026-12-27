"""被评测的“记忆系统”。每个系统只需要两个动作：ingest(一段带日期的历史会话) 和 answer(问题, 提问日期)。

    none          不带记忆：只看问题本身。下限。
    full_context  把全部历史塞进上下文（超出窗口就截掉最早的部分）。LongMemEval_S 约 115k tokens，正好卡在 128k 窗口边上。
    memory_md     nanobot / OpenClaw 风格的单文件记忆：每段会话后让模型重写一个 MEMORY.md，答题时整份放进上下文。
    ours          四层记忆。通过参数做消融：layers、mode（update / add_only）、检索权重。
"""
import json
import tempfile
from datetime import datetime
from pathlib import Path

from myagent.compaction import estimate_tokens
from myagent.personal.clock import FakeClock, fmt_time
from myagent.personal.memory.manager import MemoryManager
from myagent.personal.memory.retrieve import Weights, render_hits
from myagent.personal.memory.store import MemoryStore
from myagent.session import Session

READER_PROMPT = """你是用户的个人助理。现在是 {now}。根据下面的记忆回答用户的问题。
记忆里没有相关信息时，直接说不知道，不要编。问题涉及时间时，按记忆上标注的日期推算。

{memory}

问题：{question}"""


def parse_date(s: str) -> datetime:
    """LongMemEval 的日期形如 "2023/05/20 (Sat) 02:21"。"""
    s = s.split(" (")[0] + (" " + s.split(") ")[1] if ") " in s else "")
    for fmt in ("%Y/%m/%d %H:%M", "%Y/%m/%d", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s.strip(), fmt)
        except ValueError:
            pass
    raise ValueError(f"无法解析日期: {s}")


class NoMemory:
    def __init__(self, llm):
        self.llm = llm

    async def ingest(self, turns, when):
        pass

    async def answer(self, question, when):
        return await self.llm.complete([{"role": "user", "content": READER_PROMPT.format(
            now=fmt_time(when), memory="（没有任何记忆）", question=question)}])


class FullContext(NoMemory):
    def __init__(self, llm, budget_tokens=110_000):
        super().__init__(llm)
        self.history, self.budget = [], budget_tokens

    async def ingest(self, turns, when):
        self.history.append(f"### 会话 {fmt_time(when)}\n" + "\n".join(f"{t['role']}: {t['content']}" for t in turns))

    async def answer(self, question, when):
        kept, used = [], 0
        for block in reversed(self.history):     # 从最近的会话往前放，放不下就丢掉更早的
            used += estimate_tokens([{"c": block}])
            if used > self.budget:
                break
            kept.append(block)
        return await self.llm.complete([{"role": "user", "content": READER_PROMPT.format(
            now=fmt_time(when), memory="\n\n".join(reversed(kept)), question=question)}])


class MemoryMd(NoMemory):
    PROMPT = """下面是你维护的 MEMORY.md 和一段新对话（{when}）。把新对话里值得长期记住的关于用户的信息合并进去，
信息变了就改掉旧的。只输出新的 MEMORY.md 全文，控制在 4000 字以内。

<memory_md>
{memory}
</memory_md>

<conversation>
{conversation}
</conversation>"""

    def __init__(self, llm):
        super().__init__(llm)
        self.memory = ""

    async def ingest(self, turns, when):
        conv = "\n".join(f"{t['role']}: {t['content'][:2000]}" for t in turns)
        self.memory = (await self.llm.complete([{"role": "user", "content": self.PROMPT.format(
            when=fmt_time(when), memory=self.memory or "（空）", conversation=conv)}]))[:6000]

    async def answer(self, question, when):
        return await self.llm.complete([{"role": "user", "content": READER_PROMPT.format(
            now=fmt_time(when), memory=f"<memory_md>\n{self.memory}\n</memory_md>", question=question)}])


class Ours:
    """真实的四层记忆管线，只是把“对话”换成直接写入会话日志：LongMemEval 已经给出了助手的回复。"""

    def __init__(self, llm, embedder, *, layers=("fact", "episode", "reflection"), mode="update",
                 weights: Weights | None = None, k=10, workdir=None):
        self.llm, self.k = llm, k
        self.dir = Path(workdir or tempfile.mkdtemp(prefix="lme-"))
        self.clock = FakeClock(datetime(2000, 1, 1))
        self.store = MemoryStore(self.dir / "memory.db", self.clock)
        self.memory = MemoryManager(self.store, embedder, llm, self.clock, mode=mode, layers=layers,
                                    weights=weights, min_relevance=0.0, recall_k=k)
        self.n = 0

    async def ingest(self, turns, when):
        self.clock.set(when)
        self.n += 1
        session = Session(self.dir / f"s{self.n:04d}.jsonl", clock=self.clock.time)
        for t in turns:
            if t["role"] == "user":
                session.add_message({"role": "user", "content": t["content"]}, raw=t["content"])
            else:
                session.add_message({"role": "assistant", "content": t["content"]})
        await self.memory.archive(session)   # facts → episodes，和真实会话重置走同一条路径
        await self.memory.drain()             # 阈值触发的 reflection 也在这里跑完

    async def answer(self, question, when):
        self.clock.set(when)
        hits = await self.memory.retriever.search(question, k=self.k, kinds=self.memory.layers,
                                                  include_expired=True) if self.memory.layers else []
        mem = self.memory.core_prompt() + "\n\n<recalled_memories>\n" + (render_hits(hits) or "（无）") + "\n</recalled_memories>"
        return await self.llm.complete([{"role": "user", "content": READER_PROMPT.format(
            now=fmt_time(when), memory=mem, question=question)}])

    def close(self):
        self.store.db.close()


def build(name: str, llm, embedder, **kw):
    if name == "none":
        return NoMemory(llm)
    if name == "full_context":
        return FullContext(llm)
    if name == "memory_md":
        return MemoryMd(llm)
    presets = {
        "ours": {},
        "ours-add_only": {"mode": "add_only"},
        "ours-facts_only": {"layers": ("fact",)},
        "ours-no_episodes": {"layers": ("fact", "reflection")},
        "ours-no_reflection": {"layers": ("fact", "episode")},
        "ours-vector_only": {"weights": Weights(keyword=0.0)},
        "ours-before_d88": {"weights": Weights(importance=2.0)},     # R6 报告里的成绩是这套权重跑的
        "ours-relevance_only": {"weights": Weights(recency=0.0, importance=0.0)},
    }
    if name not in presets:
        raise ValueError(f"未知系统 {name}，可选: none full_context memory_md {' '.join(presets)}")
    return Ours(llm, embedder, **{**presets[name], **kw})


def dump_jsonl(path: Path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")