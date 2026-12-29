"""桌面端的对话历史（D71 ⑤）：从会话日志里挑出给人看的消息，只读。

为什么不直接用 Session.messages()：那是给模型的投影——用户消息里拼着召回块，压缩点之前的消息被摘要替换了。
这里要的是用户当时看到的样子：用户原话（raw）、助手的文字回复、主动消息（早报、提醒，网关以
“[主动消息 · 来源 · 时间] 正文”的形式记进主会话）。工具调用只留名字，折叠显示用。
"""
import re
from pathlib import Path

from ..session import Session

PAGE, LEAD = 50, 10                 # 一页几条；跳到某一句时，前面带几条
NAME_RE = re.compile(r"^main-\d{8}-\d{6}\.jsonl$")     # 只允许读主会话文件，防止拿 history 去读任意路径
NOTE_RE = re.compile(r"^\[(主动消息|提醒) · ([^·\]]+?)(?: · [^\]]*)?\] ?(.*)$", re.S)


def items(events: list[dict], refs: dict[int, dict] | None = None, notes: dict[int, str] | None = None) -> list[dict]:
    """会话事件 → [{role: user | assistant | proactive, text, ts, at, turn?, via?, tools?, source?, refs?}]。at 是第几个事件，跳到某一句时用（D101）。

    turn = 这一轮用户消息在日志里的下标（D74 ⑦：召回日志按它对上）；refs = {turn: {count, study, life, global}}，
    只挂在每轮最后一条回复上（中途的 interim 回复不挂）。
    notes = {turn: 回复下面由代码附的那段话}（D81 判断的原结论）：它不在会话日志里，这里补回去。
    """
    out: list[dict] = []
    tools: list[str] = []
    via = None
    turn = None
    last_ai: dict[int, dict] = {}
    for i, e in enumerate(events):
        if e.get("type") != "message" or e.get("aside"):      # aside：只给模型看的说明，比如“用户拒绝了等着的那一步”
            continue
        m = e["message"]
        role = m.get("role")
        if role == "user":
            if "raw" not in e:          # 系统替用户发起的一轮（/复盘 的访谈说明等），不是用户原话
                continue
            via = e.get("via")
            tools = []
            turn = i
            out.append({"role": "user", "text": e["raw"], "ts": e["ts"], "at": i, "turn": i, **({"via": via} if via else {})})
        elif role == "assistant":
            for call in m.get("tool_calls") or []:
                name = (call.get("function") or {}).get("name")
                if name:
                    tools.append(name)
            text = (m.get("content") or "").strip()
            if not text:
                continue
            note = NOTE_RE.match(text)
            if note and not m.get("tool_calls"):
                out.append({"role": "proactive", "text": note.group(3).strip(), "ts": e["ts"], "at": i,
                            "source": note.group(2).strip(), "reminder": note.group(1) == "提醒"})
                continue
            item = {"role": "assistant", "text": text, "ts": e["ts"], "at": i}
            if turn is not None:
                item["turn"] = turn
                last_ai[turn] = item
            if via:
                item["via"] = via
            if tools:
                item["tools"] = tools
                tools = []
            out.append(item)
    for t, item in last_ai.items():
        if (refs or {}).get(t):
            item["refs"] = refs[t]
        if (notes or {}).get(t):
            item["text"] += "\n\n" + notes[t]
    return out


def page(all_items: list[dict], before: int | None = None, limit: int = PAGE, at: int | None = None) -> dict:
    """before = 上一页最早一条的下标（不含）；不给就是最新一页。at = 要跳到第几个事件：从它前面几条一直给到最后，往下翻不会断。
    返回 {items, start, more}。"""
    if at is not None:
        k = next((k for k, x in enumerate(all_items) if x["at"] >= at), len(all_items))
        start = max(0, min(k - LEAD, len(all_items) - PAGE))
        return {"items": all_items[start:], "start": start, "more": start > 0}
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
    """归档的旧会话（不含当前这条），新的在前。

    标题取第一句用户原话；ts / end_ts 是第一条和最后一条可见消息的时间（侧栏显示起止时间）。
    只有早报、提醒、你没说过话的会话也列出来（D72 后续：以前被跳过，那几天的早报在桌面端翻不到）：
    title 为空，sources 给出里面有哪些主动消息，由前端拼成“早报 · 晚间消息”。
    切分规则不在这里定：一天一段，凌晨换；/new 随时换（gateway.needs_reset，D90）。换会话时旧会话整理进记忆。
    """
    out = []
    files = sorted((p for p in Path(sessions_dir).glob("main-*.jsonl") if NAME_RE.match(p.name)), reverse=True)
    for p in files:
        if p.name == Path(current).name:
            continue
        shown = items(Session(p).events)
        if not shown:
            continue
        msgs = [i for i in shown if i["role"] == "user"]
        entry = {"name": p.name, "ts": shown[0]["ts"], "end_ts": shown[-1]["ts"], "count": len(msgs)}
        if msgs:
            entry["title"] = msgs[0]["text"].strip().splitlines()[0][:40]
        else:
            entry["title"] = ""
            entry["sources"] = list(dict.fromkeys(i["source"] for i in shown if i["role"] == "proactive"))[:3]
        out.append(entry)
        if len(out) >= limit:
            break
    return out
