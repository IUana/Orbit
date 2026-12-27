"""会话层：append-only 的 JSONL 事件日志。模型看到的一切都必须能从日志重建。"""
import json
import time
from pathlib import Path

OUTSIDE = "可能参考过外部资料"      # 上下文里还有网页、论文时说的话：照常记，但到哪都带着这句（D92）


class Session:
    def __init__(self, path: Path, clock=time.time):
        self.path = path
        self.clock = clock               # 可注入：评测和测试用假时钟
        self.events: list[dict] = []
        if path.exists():  # resume：重放日志
            self.events = [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l]

    def append(self, type_: str, **data) -> dict:
        event = {"type": type_, "ts": self.clock(), **data}
        self.events.append(event)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:   # 先落盘，再继续
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
        return event

    def add_message(self, message: dict, **meta) -> None:
        """meta 存不进模型历史的附加信息，比如 raw（用户原话，不含召回的记忆）。"""
        self.append("message", message=message, **meta)

    def _visible(self) -> list[tuple[dict, bool]]:
        """[(消息, 里面有没有外部内容)]。压缩后的摘要是从旧消息写出来的：旧消息里有，摘要也算有。"""
        out: list[tuple[dict, bool]] = []
        for e in self.events:
            if e["type"] == "message":
                out.append((e["message"], bool(e.get("external"))))
            elif e["type"] == "compaction":
                # 压缩点：之前的消息被摘要替换，保留 kept 条最近消息
                cut = len(out) - e["kept"]
                out = [({"role": "user", "content":
                         f"<summary>\n之前的对话太长，压缩成了这份摘要（是你自己写的，不是用户的话，细节可能不全）：\n{e['summary']}\n</summary>"},
                        any(external for _, external in out[:cut]))] + out[cut:]
        return out

    def messages(self) -> list[dict]:
        """从日志推导出当前要发给模型的历史（不含 system prompt）。"""
        return [m for m, _ in self._visible()]

    def holds_external(self) -> bool:
        """模型现在看得到的内容里，还有没有外部内容（网页、论文、别的 agent 的报告）。"""
        return any(external for _, external in self._visible())

    def hidden_until(self) -> int:
        """第几个事件之前的原文，因为压缩已经不在上下文里了；没压缩过就是 0。"""
        for i in range(len(self.events) - 1, -1, -1):
            if self.events[i]["type"] == "compaction":
                said = [j for j in range(i) if self.events[j]["type"] == "message"]
                kept = self.events[i]["kept"]
                return said[-kept] if kept else i
        return 0

    def system_prompt(self) -> str | None:
        """system prompt 也是模型可见内容，变化时记一条事件；这里取最新的一条。"""
        for e in reversed(self.events):
            if e["type"] == "system_prompt":
                return e["text"]
        return None

    def user_turns(self, start: int = 0, end: int | None = None) -> list[dict]:
        """从第 start 个事件起（到 end 为止），用户亲口说的话（raw）及其时间。记忆抽取只看这些。"""
        return [{"text": e.get("raw", e["message"]["content"]), "ts": e["ts"]}
                for e in self.events[start:end]
                if e["type"] == "message" and e["message"]["role"] == "user" and "raw" in e]

    def transcript(self, start: int = 0, end: int | None = None, *, skip=()) -> list[dict]:
        """原始对话（user 原话 + assistant 文本），不经过压缩投影。生成 episode 用。skip：[(从哪个事件, 到哪个事件)]，这几段不要。
        读外部内容那一轮的回复（tainted）只留一个占位，外部内容不经由摘要进入长期记忆；之后几轮的回复照常给，
        但注明可能参考过外部资料：它可能把网页里的说法又讲了一遍（D92）。"""
        out = []
        for i, e in enumerate(self.events[start:end], start):
            if e["type"] != "message" or any(a <= i < b for a, b in skip):
                continue
            m = e["message"]
            if m["role"] == "user" and "raw" in e:
                out.append({"role": "user", "text": e["raw"], "ts": e["ts"]})
            elif m["role"] == "assistant" and m.get("content"):
                near = not e.get("tainted") and bool(e.get("after_external"))
                text = "（这条回复引用了外部内容，内容不进入长期记忆）" if e.get("tainted") else f"（{OUTSIDE}）" * near + m["content"]
                out.append({"role": "assistant", "text": text, "ts": e["ts"], **({"after_external": True} if near else {})})
        return out

    def span(self) -> tuple[float, float] | None:
        """第一条和最后一条消息的时间；还没有消息就是 None。"""
        ts = [e["ts"] for e in self.events if e["type"] == "message"]
        return (ts[0], ts[-1]) if ts else None