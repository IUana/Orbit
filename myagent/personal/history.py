"""桌面端的对话历史（D71 ⑤）：从会话日志里挑出给人看的消息，只读。

为什么不直接用 Session.messages()：那是给模型的投影——用户消息里拼着召回块，压缩点之前的消息被摘要替换了。
这里要的是用户当时看到的样子：用户原话（raw）、助手的文字回复、主动消息（早报、提醒，网关以
“[主动消息 · 来源 · 时间] 正文”的形式记进主会话）。工具调用只留名字，折叠显示用。
"""
import re
from pathlib import Path

from ..session import Session

PAGE = 50
NAME_RE = re.compile(r"^main-\d{8}-\d{6}\.jsonl$")     # 只允许读主会话文件，防止拿 history 去读任意路径
_NOTE = re.compile(r"^\[(主动消息|提醒) · ([^·\]]+?)(?: · [^\]]*)?\] ?(.*)$", re.S)


def items(events: list[dict]) -> list[dict]:
    """会话事件 → [{role: user | assistant | proactive, text, ts, via?, tools?, source?}]。"""
    out: list[dict] = []
    tools: list[str] = []
    via = None
    for e in events:
        if e.get("type") != "message":
            continue
        m = e["message"]
        role = m.get("role")
        if role == "user":
            if "raw" not in e:          # 系统替用户发起的一轮（/复盘 的访谈说明等），不是用户原话
                continue
            via = e.get("via")
            tools = []
            out.append({"role": "user", "text": e["raw"], "ts": e["ts"], **({"via": via} if via else {})})
        elif role == "assistant":
            for call in m.get("tool_calls") or []:
                name = (call.get("function") or {}).get("name")
                if name:
                    tools.append(name)
            text = (m.get("content") or "").strip()
            if not text:
                continue
            note = _NOTE.match(text)
            if note and not m.get("tool_calls"):
                out.append({"role": "proactive", "text": note.group(3).strip(), "ts": e["ts"],
                            "source": note.group(2).strip(), "reminder": note.group(1) == "提醒"})
                continue
            item = {"role": "assistant", "text": text, "ts": e["ts"]}
            if via:
                item["via"] = via
            if tools:
                item["tools"] = tools
                tools = []
            out.append(item)
    return out


def page(all_items: list[dict], before: int | None = None, limit: int = PAGE) -> dict:
    """before = 上一页最早一条的下标（不含）；不给就是最新一页。返回 {items, start, more}。"""
    end = len(all_items) if before is None else max(0, min(int(before), len(all_items)))
    limit = max(1, min(int(limit or PAGE), 200))
    start = max(0, end - limit)
    return {"items": all_items[start:end], "start": start, "more": start > 0}


def session_path(sessions_dir: Path, name: str | None, current: Path) -> Path:
    """name 为空 = 当前主会话；否则只认 sessions 目录下的主会话文件名。"""
    if not name:
        return current
    if not NAME_RE.match(name):
        raise ValueError("没有这个会话")
    path = Path(sessions_dir) / name
    if not path.is_file():
        raise ValueError("没有这个会话")
    return path


def list_sessions(sessions_dir: Path, current: Path, limit: int = 30) -> list[dict]:
    """归档的旧会话（不含当前这条），新的在前；标题取第一句用户原话。"""
    out = []
    files = sorted((p for p in Path(sessions_dir).glob("main-*.jsonl") if NAME_RE.match(p.name)), reverse=True)
    for p in files:
        if p.name == Path(current).name:
            continue
        msgs = [i for i in items(Session(p).events) if i["role"] == "user"]
        if not msgs:
            continue
        out.append({"name": p.name, "title": msgs[0]["text"].strip().splitlines()[0][:40], "ts": msgs[0]["ts"],
                    "count": len(msgs)})
        if len(out) >= limit:
            break
    return out
