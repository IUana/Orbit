"""桌面端“执行轨迹”页的数据（D82）：只读 traces.jsonl、会话日志和 llm_usage，不写库、不调模型。

列表是一次次执行（一轮对话、一个定时任务……），详情是这一次的时间线：每一步从什么时候开始、花了多久、谁套着谁。
轨迹文件只存了短预览（trace 不重复存全文），完整一点的参数、结果和回复从会话日志里取，按顺序对到每一步上。

几个和直觉不一样的地方：
- span 在结束时才落盘，ts 是结束时刻，开始 = ts − 耗时；没结束的从 tracer.open 里拿，算“正在运行”。
- 记忆整理是回复发出之后才在后台跑的，挂在同一轮下面但不占这一轮的时间，时间线因此会比整轮长。
- D82 之前的记录没有模型耗时（每步记成 0），用“这一步开始到下一件事开始”估出来，标 estimated。
工具结果、模型回复都可能带外部内容，前端一律用 textContent 显示。
"""
from collections import defaultdict
from pathlib import Path

from ..session import Session
from .history import NAME_RE
from .names import table, title

STATUS = {"ok": "完成", "error": "出错", "cancelled": "被中断", "running": "正在运行", "blocked": "没有执行", "warning": "告警"}
CALLERS = {"main": "对话", "bg": "后台", "quarantine": "分读器"}
CHOICES = {"once": "允许了一次", "task": "本任务内都允许", "deny": "拒绝了", "timeout": "超时没人答，按拒绝处理",
           "later": "当时没人点，留着等你批准", "gone": "没发出去，按拒绝处理"}
SHOWS = ("all", "chat", "jobs", "error")
NOT_JOBS = {"run", "memory", "card", "ws", "error"}         # 其余的都算后台任务，扩展自己记的种类也在里面
ROUTINE = {"heartbeat", "urgent-check"}       # 默认收起：每小时一次的截止日检查，和 D89 之前每半小时一次的例行检查
PAGE, MAX_LIST = 60, 600
CLIP, BUDGET = 1500, 150_000                  # 单段文字上限；一次详情的总上限（本机协议一行最多 1 MB）
SKIPPED = ("[ERROR] 已跳过", "[ERROR] 未知工具", "[ERROR] 参数不是合法 JSON", "[ERROR] 上一条回复被输出长度")


def _span(rec: dict, now: float) -> dict:
    """统一成 {start, end, ...}。落盘的 ts 是结束时刻；没结束的到现在为止。"""
    if "start" in rec:
        start, end = rec["start"], max(now, rec["start"])
    else:
        end = float(rec.get("ts") or 0)
        start = end - float(rec.get("duration_ms") or 0) / 1000.0
    return {"id": rec["span_id"], "parent": rec.get("parent_span_id"), "kind": rec.get("kind") or "", "name": str(rec.get("name") or ""),
            "status": rec.get("status") or "ok", "error": rec.get("error"), "attrs": rec.get("attrs") or {}, "start": start, "end": end}


def _root(group: list[dict]) -> dict:
    return next((s for s in group if s["parent"] is None), None) or min(group, key=lambda s: s["start"])


def _title(root: dict) -> str:
    if root["kind"] == "run":
        return str(root["attrs"].get("input") or "").strip() or "（系统发起的一轮）"
    return title(root["kind"], root["name"])


def _kind(kind: str) -> str:
    return table().get(kind, kind)


def _groups(spans: list[dict], live: list[dict], now: float) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = defaultdict(list)
    seen = set()
    for rec in [*spans, *live]:
        if rec.get("trace_id") and rec.get("span_id") and rec["span_id"] not in seen:     # 读文件时刚好结束的，两边都有
            seen.add(rec["span_id"])
            out[rec["trace_id"]].append(_span(rec, now))
    return out


def _status(root: dict, group: list[dict]) -> str:
    if root["status"] in ("running", "cancelled", "error"):
        return root["status"]
    return "ok"


def _tokens(store, ids: list[str]) -> dict[str, int]:
    out = {}
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        out |= dict(store.db.execute("SELECT trace_id, SUM(prompt_tokens + completion_tokens) FROM llm_usage WHERE trace_id IN"
                                     f" ({','.join('?' * len(part))}) GROUP BY trace_id", part).fetchall())
    return out


def overview(store, clock, spans: list[dict], live: list[dict], *, show: str = "all", routine: bool = False, limit=None) -> dict:
    if show not in SHOWS:
        raise ValueError(f"不认识的筛选：{show}")
    limit = max(1, min(int(limit or PAGE), MAX_LIST))
    rows, hidden = [], 0
    for tid, group in _groups(spans, live, clock.time()).items():
        root = _root(group)
        errors = sum(s["status"] == "error" for s in group)
        if show == "error" and not errors:
            continue
        if show == "chat" and root["kind"] != "run" or show == "jobs" and root["kind"] in NOT_JOBS:
            continue
        # 例行检查、按钮、渠道重连：没出错就不值得看
        if (root["kind"] in ("card", "ws") or root["name"] in ROUTINE) and not errors and not routine:
            hidden += 1
            continue
        rows.append({"id": tid, "kind": root["kind"], "kind_label": _kind(root["kind"]), "title": _title(root),
                     "at": root["start"], "duration_ms": round((root["end"] - root["start"]) * 1000), "status": _status(root, group),
                     "status_label": STATUS.get(_status(root, group), root["status"]),
                     "tools": sum(s["kind"] == "tool" for s in group), "errors": errors})
    rows.sort(key=lambda r: r["at"], reverse=True)
    page = rows[:limit]
    tokens = _tokens(store, [r["id"] for r in page])
    return {"traces": [{**r, "tokens": tokens.get(r["id"], 0)} for r in page], "hidden": hidden, "more": len(rows) > limit, "total": len(rows)}


def session_events(home: Path, spans: list[dict]) -> tuple[dict | None, list[dict] | None, str]:
    """这次执行在会话日志里的那一段：(记着区间的 span, 事件, 取不到的原因)。

    例行巡检的日志超过大小会轮转，记下的区间会指到新文件里完全不相干的内容，所以要核对时间。"""
    root = next((s for s in spans if (s.get("attrs") or {}).get("session") and (s.get("attrs") or {}).get("events")), None)
    if root is None:
        return None, None, "没有关联的会话区间（只有对话和要调模型的定时任务才有）"
    name = root["attrs"]["session"]
    path = (Path(home) / name).resolve()
    if not path.is_relative_to(Path(home).resolve()) or not path.is_file():
        return root, None, f"会话文件 {name} 不在了（可能已轮转）"
    start, end = root["attrs"]["events"]
    events = Session(path).events
    if end > len(events):
        return root, None, f"会话文件 {name} 比记录的短（可能已轮转）"
    events = events[start:end]
    begin = float(root["ts"]) - float(root.get("duration_ms") or 0) / 1000.0
    if events and not begin - 5 <= events[-1]["ts"] <= float(root["ts"]) + 5:
        return root, None, f"会话文件 {name} 已经轮转，对不上这次执行"
    return root, events, ""


class _Clip:
    """详情里的文字：单段限长，总量也限长，免得一次几十步的任务撑破协议的一行。"""

    def __init__(self):
        self.left = BUDGET

    def __call__(self, text, n: int = CLIP) -> str:
        text = str(text or "").strip()
        n = min(n, max(self.left, 200))
        self.left -= min(len(text), n)
        return text if len(text) <= n else f"{text[:n]}\n…（共 {len(text)} 字，只显示开头）"


def _content(events: list[dict], clip: _Clip) -> dict:
    """从会话日志拆出：这一轮的输入、召回块、每一步模型说了什么、每个工具调用的参数和结果。"""
    out = {"input": "", "context": "", "steps": [], "calls": [], "summaries": [e["summary"] for e in events if e.get("type") == "compaction"]}
    results = {e["message"].get("tool_call_id"): e["message"].get("content") or "" for e in events
               if e.get("type") == "message" and e["message"].get("role") == "tool"}
    for e in events:
        if e.get("type") != "message":
            continue
        m = e["message"]
        text = m.get("content") or ""
        if m.get("role") == "user" and not out["input"]:
            raw = e.get("raw", text)
            out["input"], out["context"] = raw, text.removesuffix(raw).strip() if "raw" in e else ""
        elif m.get("role") == "assistant":
            calls = m.get("tool_calls") or []
            out["steps"].append({"text": text, "calls": [c["function"]["name"] for c in calls]})
            out["calls"] += [{"name": c["function"]["name"], "args": c["function"].get("arguments") or "", "result": results.get(c["id"], "")}
                             for c in calls]
    return out


def _take_call(calls: list[dict], name: str, blocked: bool) -> dict | None:
    """按顺序找这个工具 span 对应的调用。没真的执行的（跳过、参数坏了）当时没留 span，要让过去。"""
    for i, c in enumerate(calls):
        if c["name"] != name or c["result"].startswith(SKIPPED) or c["result"].startswith("[ERROR] 调用被拦截") != blocked:
            continue
        return calls.pop(i)
    return None


def _estimate(group: list[dict]):
    """老记录的模型耗时：这一步开始，到同一层下一件事开始（没有就到整轮结束）。等审批的时间当时没单独记，会算进来。"""
    ends = {s["id"]: s["end"] for s in group}
    for s in group:
        if s["kind"] == "step" and s["end"] == s["start"] and "prompt_tokens" not in s["attrs"]:
            later = [x["start"] for x in group if x is not s and x["parent"] == s["parent"] and x["kind"] in ("step", "tool") and x["start"] >= s["start"]]
            s["end"] = max(s["start"], min(later, default=ends.get(s["parent"], s["end"])))
            s["estimated"] = True


def _tree(group: list[dict]) -> list[tuple[int, dict]]:
    ids = {s["id"] for s in group}
    kids = defaultdict(list)
    for s in group:
        kids[s["parent"] if s["parent"] in ids else None].append(s)
    out = []

    # 同一层按落盘的先后排，不按开始时刻排：Windows 上系统时钟一格约 15 毫秒，挨得近的几步按时刻排会乱
    def walk(parent, depth):
        for s in kids[parent]:
            out.append((depth, s))
            walk(s["id"], depth + 1)
    walk(None, 0)
    return out


def _label(s: dict) -> str:
    kind, name = s["kind"], s["name"]
    if kind == "step":
        return f"模型第 {name.partition(':')[2] or '?'} 步"
    if kind in ("tool", "approval"):
        return name
    fixed = {"compaction": "压缩上下文", "steered": "用户插话"}.get(kind)
    return fixed or (_kind(kind) if kind == "run" else _title(s))


def detail(store, clock, home: Path, spans: list[dict], live: list[dict], trace_id: str, logs: list[dict]) -> dict:
    now = clock.time()
    raw = [s for s in spans if s.get("trace_id") == trace_id]
    group = _groups(raw, [s for s in live if s["trace_id"] == trace_id], now).get(trace_id)
    if not group:
        raise ValueError("找不到这条轨迹，可能太旧已经清掉了")
    _estimate(group)
    root = _root(group)
    begin, end = min(s["start"] for s in group), max(s["end"] for s in group)
    clip = _Clip()
    _, events, why = session_events(home, raw)
    if root["status"] == "running":
        why = "还在运行，结束后才能看到每一步的内容"
    log = _content(events or [], clip)
    calls, step_no = list(log["calls"]), 0
    rows = []
    for depth, s in _tree(group):
        parts = []
        a = s["attrs"]
        if s["kind"] == "step":
            said = log["steps"][step_no] if step_no < len(log["steps"]) and s["status"] == "ok" else None
            step_no += s["status"] == "ok"
            if said:
                parts.append(["说了什么", clip(said["text"])])
                parts.append(["决定调用", "、".join(said["calls"])])
            if a.get("prompt_tokens"):
                parts.append(["输入长度", f"{a['prompt_tokens']} token"])
        elif s["kind"] == "tool":
            c = _take_call(calls, s["name"], s["status"] == "blocked") if s["status"] != "cancelled" else None
            parts += [["参数", clip(c["args"] if c else a.get("args"))], ["结果", clip(c["result"] if c else a.get("preview"))]]
        elif s["kind"] == "approval":
            parts.append(["你的选择", CHOICES.get(a.get("choice"), a.get("choice") or "")])
        elif s["kind"] == "steered":
            parts.append(["内容", clip(a.get("text"))])
        elif s["kind"] == "compaction" and a.get("tokens_before"):
            parts.append(["压缩前", f"约 {a['tokens_before']} token"])
            if s["status"] == "ok" and a.get("tokens_after"):
                parts.append(["压缩后", f"约 {a['tokens_after']} token"])
                parts.append(["摘要", clip(log["summaries"].pop(0) if log["summaries"] else "")])
        if s["error"] and not any(str(s["error"]) in p[1] for p in parts):      # 工具的报错就是它的结果，不写两遍
            parts.append(["错误", clip(s["error"])])
        rows.append({"id": s["id"], "depth": depth, "kind": s["kind"], "label": _label(s), "status": s["status"],
                     "status_label": STATUS.get(s["status"], s["status"]), "estimated": bool(s.get("estimated")),
                     "offset_ms": round((s["start"] - begin) * 1000, 1), "duration_ms": round((s["end"] - s["start"]) * 1000, 1),
                     "parts": [p for p in parts if p[1]]})
    status = _status(root, group)
    usage: dict[tuple, dict] = {}
    for u in store.usage_rows(trace_id=trace_id):
        key = (u["caller"], u["model"])
        acc = usage.setdefault(key, {"caller": CALLERS.get(u["caller"]) or _kind(u["caller"]), "model": u["model"], "calls": 0, "input": 0, "output": 0, "estimated": False})
        acc["calls"] += 1
        acc["input"] += u["prompt_tokens"]
        acc["output"] += u["completion_tokens"]
        acc["estimated"] |= bool(u.get("estimated"))
    session = Path(str(root["attrs"].get("session") or "")).name
    return {"id": trace_id, "kind": root["kind"], "kind_label": _kind(root["kind"]), "title": _title(root),
            "status": status, "status_label": STATUS.get(status, status), "at": root["start"], "total_ms": round((end - begin) * 1000, 1),
            "duration_ms": round((root["end"] - root["start"]) * 1000, 1), "spans": rows, "share": _share(root, group),
            "input": clip(log["input"]), "context": clip(log["context"], 4000), "reply": clip(log["steps"][-1]["text"] if log["steps"] else "", 4000),
            "why": why if events is None else "", "usage": list(usage.values()), "session": session if NAME_RE.match(session) else "",
            "logs": [{"at": str(e.get("ts") or "")[11:19], "level": e.get("level"), "text": clip(e.get("msg"), 300)} for e in logs]}


def _share(root: dict, group: list[dict]) -> list[dict]:
    """这一轮的时间花在哪：模型 / 工具 / 等用户确认 / 其他。没有模型步骤的（比如点按钮）不分。"""
    total = root["end"] - root["start"]
    if total <= 0 or not any(s["kind"] == "step" for s in group):
        return []
    took = {k: sum(max(0.0, min(s["end"], root["end"]) - max(s["start"], root["start"])) for s in group if s["kind"] == k)
            for k in ("step", "tool", "approval")}
    took["other"] = max(0.0, total - sum(took.values()))
    labels = {"step": "等模型", "tool": "跑工具", "approval": "等你确认", "other": "其他"}
    return [{"key": k, "label": labels[k], "ms": round(v * 1000)} for k, v in took.items() if v >= 0.001]
