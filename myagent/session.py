"""会话层：append-only 的 JSONL 事件日志。模型看到的一切都必须能从日志重建。

程序随时可能被强行结束（断电、被杀），日志要读得回来、接得下去（D97）：
- 最后一行只写了一半：读的时候跳过，下次写之前挪到旁边的 .broken 文件，不删；
- 中间有一行坏了：留在原处，内存里放一个占位。后面的事件编号不能变，记忆、作答、轨迹都按编号指过来；
- 工具调用没有结果：写下一条消息之前补上，不然模型服务会拒收整段对话。
"""
import json
import logging
import os
import time
from pathlib import Path

log = logging.getLogger("myagent.session")

OUTSIDE = "可能参考过外部资料"      # 上下文里还有网页、论文时说的话：照常记，但到哪都带着这句（D92）
INTERRUPTED = ("程序在执行这一步时被强行结束，没有留下结果：可能没做，也可能做完了或只做了一半。"
               "要接着做，先查清楚现在是什么状态，不要直接重做一遍。")
NOT_STARTED = "没有执行：轮到这一步之前，程序被强行结束了。"


def _parse(line: bytes) -> dict | None:
    try:
        event = json.loads(line.decode("utf-8"))
    except ValueError:                   # 半行、断电留下的一串 0、编码坏了
        return None
    return event if isinstance(event, dict) and "type" in event else None


class Session:
    fsync = True        # 每条都等真的写到盘上再继续：断电时最多丢正在写的那一条。测试里关掉

    def __init__(self, path: Path, clock=time.time):
        self.path = path
        self.clock = clock               # 可注入：评测和测试用假时钟
        self.events: list[dict] = []
        self.open_calls: list[dict] = [] # 已经发起、还没有结果的工具调用
        self._tail: tuple[int, bytes] | None = None      # 末尾没有换行的那一段：(从哪个字节开始, 内容)
        if path.exists():  # resume：重放日志
            self._load(path.read_bytes())

    def _load(self, raw: bytes):
        """只读不写：别的地方也会打开同一份日志来看。"""
        *lines, tail = raw.split(b"\n")      # 只按换行切：str.splitlines 会把用户话里的 U+2028 也当成换行，整份日志就读不了了
        for n, line in enumerate(lines, 1):
            if not line.strip():
                continue
            event = _parse(line)
            if event is None:
                log.warning("会话日志 %s 第 %d 行读不出来，跳过这一条", self.path.name, n)
                event = {"type": "broken", "ts": self.events[-1]["ts"] if self.events else 0.0}
            self._keep(event)
        if tail.strip():
            self._tail = (len(raw) - len(tail), tail)
            if (event := _parse(tail)) is not None:      # 内容是完整的，只差一个换行
                self._keep(event)

    def _mend(self):
        """接着写之前先把末尾收拾好。写了一半的挪到 .broken；内容完整的补上换行。"""
        (at, tail), self._tail = self._tail, None
        with self.path.open("rb+") as f:
            f.seek(at)
            if f.read() != tail:         # 别人已经收拾过、又往后写了
                return
            if _parse(tail) is not None:
                f.write(b"\n")
                return
            with self.path.with_name(self.path.name + ".broken").open("ab") as side:      # 先存副本再截断：这中间又断电也不丢
                side.write(tail + b"\n")
            f.truncate(at)
        log.warning("会话日志 %s 最后一行没写完，已挪到 %s.broken", self.path.name, self.path.name)

    def _keep(self, event: dict):
        self.events.append(event)
        if event["type"] != "message":
            return
        m = event["message"]
        if m["role"] == "tool":
            self.open_calls = [c for c in self.open_calls if c["id"] != m.get("tool_call_id")]
        else:
            self.open_calls = list(m.get("tool_calls") or [])

    def append(self, type_: str, **data) -> dict:
        if type_ == "message" and data["message"]["role"] != "tool" and self.open_calls:
            self.close_calls()
        event = {"type": type_, "ts": self.clock(), **data}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self._tail:
            self._mend()
        line = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
        with self.path.open("ab") as f:   # 先落盘，再继续
            at = f.tell()
            try:
                f.write(line)
                f.flush()
                if self.fsync:
                    os.fsync(f.fileno())
            except OSError:               # 比如磁盘满了：别留半行，不然下一条会接在它后面，两条都读不出来
                f.truncate(at)
                raise
        self._keep(event)
        return event

    def add_message(self, message: dict, **meta) -> None:
        """meta 存不进模型历史的附加信息，比如 raw（用户原话，不含召回的记忆）。"""
        self.append("message", message=message, **meta)

    def close_calls(self, first: str = INTERRUPTED):
        """给没有结果的工具调用补上一条。工具是一个一个跑的：第一个可能做了一半，后面的肯定还没开始。"""
        for i, call in enumerate(list(self.open_calls)):
            self.add_message({"role": "tool", "tool_call_id": call["id"], "content": NOT_STARTED if i else first}, interrupted=True)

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
        """从第 start 个事件起（到 end 为止），用户亲口说的话（raw）、时间，和它是第几个事件。记忆抽取只看这些。"""
        return [{"text": e.get("raw", e["message"]["content"]), "ts": e["ts"], "at": i}
                for i, e in enumerate(self.events[start:end], start)
                if e["type"] == "message" and e["message"]["role"] == "user" and "raw" in e]

    def transcript(self, start: int = 0, end: int | None = None, *, skip=()) -> list[dict]:
        """原始对话（user 原话 + assistant 文本），不经过压缩投影，at 是第几个事件。生成 episode 用。skip：[(从哪个事件, 到哪个事件)]，这几段不要。
        读外部内容那一轮的回复（tainted）只留一个占位，外部内容不经由摘要进入长期记忆；之后几轮的回复照常给，
        但注明可能参考过外部资料：它可能把网页里的说法又讲了一遍（D92）。"""
        out = []
        for i, e in enumerate(self.events[start:end], start):
            if e["type"] != "message" or any(a <= i < b for a, b in skip):
                continue
            m = e["message"]
            if m["role"] == "user" and "raw" in e:
                out.append({"role": "user", "text": e["raw"], "ts": e["ts"], "at": i})
            elif m["role"] == "assistant" and m.get("content"):
                near = not e.get("tainted") and bool(e.get("after_external"))
                text = "（这条回复引用了外部内容，内容不进入长期记忆）" if e.get("tainted") else f"（{OUTSIDE}）" * near + m["content"]
                out.append({"role": "assistant", "text": text, "ts": e["ts"], "at": i, **({"after_external": True} if near else {})})
        return out

    def span(self) -> tuple[float, float] | None:
        """第一条和最后一条消息的时间；还没有消息就是 None。"""
        ts = [e["ts"] for e in self.events if e["type"] == "message"]
        return (ts[0], ts[-1]) if ts else None