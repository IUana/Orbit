"""结构化日志与执行 Trace（纯标准库，异步安全 ContextVar 关联）。

解决长跑无人值守时的三大可观测性问题：
1. 有的第三方 SDK 自带写 stdout 的 StreamHandler，断线重连会重复刷屏并绕过文件日志（mute_console）；
2. httpx INFO 日志刷屏淹没真实告警；
3. 主会话、cron、后台记忆任务缺少 trace_id 关联、分阶段耗时与 /trace 自查入口。
"""
import asyncio
import json
import logging
import threading
import time
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .clock import sched_zone

TRACE_ID: ContextVar[str | None] = ContextVar("myagent_trace_id", default=None)
SPAN_ID: ContextVar[str | None] = ContextVar("myagent_span_id", default=None)

_NOISY_LOGGERS = ("httpx", "httpcore", "openai._base_client")
_MUTED: set[str] = set()
_UNSET = object()


def _fmt_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, sched_zone()).isoformat(timespec="milliseconds")


class ZoneFormatter(logging.Formatter):
    """文本日志的 asctime 用用户时区（D50 / D56 ⑥）：本机是 UTC-8，12-09 排查时把 11:30 的提醒看成了 19:30。"""

    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, sched_zone())
        return dt.strftime(datefmt) if datefmt else f"{dt:%Y-%m-%d %H:%M:%S},{int(record.msecs):03d}"


class JsonlFormatter(logging.Formatter):
    """每条日志写成单行 UTF-8 JSON，自动带上当前异步上下文的 trace_id / span_id。"""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict = {
            "ts": _fmt_iso(record.created),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        tid = getattr(record, "trace_id", None) or TRACE_ID.get()
        sid = getattr(record, "span_id", None) or SPAN_ID.get()
        if tid:
            payload["trace_id"] = tid
        if sid:
            payload["span_id"] = sid
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


class _ConsoleNoiseFilter(logging.Filter):
    """mute_console 过的 SDK 只落文件，不刷爆终端交互提示，除非达到 CRITICAL。"""

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name not in _MUTED or record.levelno >= logging.CRITICAL


def mute_console(name: str) -> None:
    """移除 SDK 在 import 时给自己的 logger 挂的 stdout StreamHandler，改由 root 统一落盘。import 完它再调。"""
    _MUTED.add(name)
    logger = logging.getLogger(name)
    for h in list(logger.handlers):
        if type(h) is logging.StreamHandler:
            logger.removeHandler(h)
    logger.setLevel(logging.WARNING)
    logger.propagate = True


def setup_structured_logging(home: Path) -> Path:
    """配置双文件落盘（myagent.log + events.jsonl）并安静终端、抑制第三方噪音。幂等可重入。"""
    logs_dir = Path(home) / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = logs_dir / "myagent.log"
    events_path = logs_dir / "events.jsonl"

    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_myagent_handler", False):
            root.removeHandler(h)
            try:
                h.close()
            except Exception:
                pass

    text_handler = RotatingFileHandler(log_path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    text_handler.setLevel(logging.INFO)
    text_handler.setFormatter(ZoneFormatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    text_handler._myagent_handler = True  # type: ignore[attr-defined]

    jsonl_handler = RotatingFileHandler(events_path, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
    jsonl_handler.setLevel(logging.INFO)
    jsonl_handler.setFormatter(JsonlFormatter())
    jsonl_handler._myagent_handler = True  # type: ignore[attr-defined]

    root.setLevel(logging.INFO)
    for h in root.handlers:
        if type(h) is logging.StreamHandler:
            h.setLevel(logging.WARNING)
            if not any(isinstance(f, _ConsoleNoiseFilter) for f in h.filters):
                h.addFilter(_ConsoleNoiseFilter())

    root.addHandler(text_handler)
    root.addHandler(jsonl_handler)

    for name in _NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    return log_path


def attach_usage_recorder(llm, store, caller: str) -> None:
    """给一个模型对象挂上 token 记账（D45）。trace_id 取调用当时的异步上下文，所以能和 run / cron span 对上。

    同一个模型对象被多处共用时（比如没单独配隔离分读器），以最后一次挂上的 caller 为准。"""
    def on_usage(usage: dict) -> None:
        store.record_llm_usage(caller, usage, trace_id=TRACE_ID.get())
    llm.on_usage = on_usage


def _clip(text, n: int = 160) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n] + "…"


def render_replay(trace_id: str, root: dict, events: list[dict], usage: list[dict]) -> str:
    """把一个 run 在会话日志里的那一段渲染成可读的回放：用户原话 → 模型回复 / 工具调用 → 工具结果。

    会话日志是模型可见内容的唯一来源（不变量 2），所以回放读日志而不是读 trace：trace 只存了预览。"""
    attrs = root.get("attrs") or {}
    lines = [f"回放 {trace_id}：[{root.get('kind')}] {root.get('name')} · {str(root.get('iso', ''))[:19]} · "
             f"{root.get('status')} · {root.get('duration_ms')}ms",
             f"会话 {attrs.get('session')} 事件 {attrs.get('events')}"]
    for e in events:
        t = e.get("type")
        if t == "system_prompt":
            lines.append(f"· [system prompt 更新] {len(e.get('text') or '')} 字")
        elif t == "compaction":
            lines.append(f"· [压缩] 保留 {e.get('kept')} 条，摘要 {_clip(e.get('summary'), 80)}")
        elif t == "message":
            m = e.get("message") or {}
            role = m.get("role")
            if role == "user":
                tag = "用户（steer）" if e.get("steered") else "用户"
                lines.append(f"👤 {tag}：{_clip(e.get('raw', m.get('content')), 300)}")
            elif role == "assistant":
                if m.get("content"):
                    lines.append(f"🤖 {_clip(m['content'], 300)}" + (" [tainted]" if e.get("tainted") else ""))
                for c in m.get("tool_calls") or []:
                    fn = c.get("function") or {}
                    lines.append(f"  🔧 {fn.get('name')}({_clip(fn.get('arguments'), 160)})")
            elif role == "tool":
                lines.append(f"  ↳ {_clip(m.get('content'), 160)}")
    if usage:
        by_caller: dict[str, list[int]] = {}
        for u in usage:
            acc = by_caller.setdefault(u["caller"], [0, 0, 0])
            acc[0] += 1
            acc[1] += u["prompt_tokens"]
            acc[2] += u["completion_tokens"]
        est = "（含粗估）" if any(u.get("estimated") for u in usage) else ""
        lines.append("token" + est + "：" + "；".join(
            f"{c} {n} 次 in {pi} / out {po}" for c, (n, pi, po) in sorted(by_caller.items())))
    return "\n".join(lines)


class SpanHandle:
    """span 上下文句柄，允许在执行过程中补充属性或状态。"""

    def __init__(self, trace_id: str, span_id: str, parent_span_id: str | None, kind: str, name: str, attrs: dict):
        self.trace_id = trace_id
        self.span_id = span_id
        self.parent_span_id = parent_span_id
        self.kind = kind
        self.name = name
        self.attrs = dict(attrs)
        self.status = "ok"
        self.error: str | None = None

    def set_attr(self, key: str, value) -> None:
        self.attrs[key] = value

    def set_status(self, status: str, error: str | None = None) -> None:
        self.status = status
        if error is not None:
            self.error = error


class Tracer:
    """轻量级 JSONL 执行轨迹记录器（traces.jsonl + events.jsonl 查询）。"""

    def __init__(self, trace_path: Path, clock, *, events_path: Path | None = None, max_bytes: int = 5 * 1024 * 1024):
        self.trace_path = Path(trace_path)
        self.events_path = Path(events_path) if events_path else self.trace_path.with_name("events.jsonl")
        self.clock = clock
        self.max_bytes = max_bytes
        self._lock = threading.Lock()
        self.open: dict[str, dict] = {}      # 还没结束的 span（结束时才落盘）：轨迹页靠它显示正在跑的任务

    @staticmethod
    def new_trace_id() -> str:
        return f"tr-{uuid.uuid4().hex[:8]}"

    @staticmethod
    def new_span_id() -> str:
        return f"sp-{uuid.uuid4().hex[:8]}"

    def _write_span(self, rec: dict) -> None:
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self._lock:
            self.trace_path.parent.mkdir(parents=True, exist_ok=True)
            if self.trace_path.exists() and self.trace_path.stat().st_size >= self.max_bytes:
                backup = self.trace_path.with_name(self.trace_path.name + ".1")
                if backup.exists():
                    backup.unlink()
                self.trace_path.replace(backup)
            with self.trace_path.open("a", encoding="utf-8") as f:
                f.write(line)

    def record_span(
        self,
        kind: str,
        name: str,
        *,
        trace_id: str | None = None,
        parent_span_id=_UNSET,
        span_id: str | None = None,
        status: str = "ok",
        duration_ms: float = 0.0,
        error: str | None = None,
        attrs: dict | None = None,
    ) -> dict:
        ts = float(self.clock.time())
        psid = SPAN_ID.get() if parent_span_id is _UNSET else parent_span_id
        rec = {
            "ts": ts,
            "iso": _fmt_iso(ts),
            "trace_id": trace_id or TRACE_ID.get() or self.new_trace_id(),
            "span_id": span_id or self.new_span_id(),
            "parent_span_id": psid,
            "kind": kind,
            "name": name,
            "status": status,
            "duration_ms": round(float(duration_ms), 2),
        }
        if error:
            rec["error"] = str(error)[:500]
        if attrs:
            rec["attrs"] = attrs
        self._write_span(rec)
        return rec

    @contextmanager
    def span(
        self,
        kind: str,
        name: str,
        *,
        trace_id: str | None = None,
        parent_span_id=_UNSET,
        attrs: dict | None = None,
    ):
        tid = trace_id or TRACE_ID.get() or self.new_trace_id()
        psid = SPAN_ID.get() if parent_span_id is _UNSET else parent_span_id
        sid = self.new_span_id()
        handle = SpanHandle(tid, sid, psid, kind, name, attrs or {})
        t_tok = TRACE_ID.set(tid)
        s_tok = SPAN_ID.set(sid)
        t0 = time.perf_counter()
        self.open[sid] = {"trace_id": tid, "span_id": sid, "parent_span_id": psid, "kind": kind, "name": name,
                          "status": "running", "start": float(self.clock.time()), "attrs": handle.attrs}
        try:
            yield handle
        except asyncio.CancelledError:
            handle.status = "cancelled"
            raise
        except BaseException as exc:
            handle.status = "error"
            handle.error = f"{type(exc).__name__}: {exc}"
            raise
        finally:
            dur = (time.perf_counter() - t0) * 1000.0
            self.open.pop(sid, None)
            self.record_span(
                kind,
                name,
                trace_id=tid,
                parent_span_id=psid,
                span_id=sid,
                status=handle.status,
                duration_ms=dur,
                error=handle.error,
                attrs=handle.attrs or None,
            )
            SPAN_ID.reset(s_tok)
            TRACE_ID.reset(t_tok)

    def agent_event_hook(self, *, trace_id: str | None = None, parent_span_id: str | None = None):
        """返回挂载到 Agent.on('event', ...) 的回调，追踪 step / tool / compaction / hook_error。

        一步 = 一次模型调用，结束时才记（D82）：以前在开始时记一条、耗时恒为 0，看不出时间花在模型还是工具上。"""
        active_tools: dict[str, list[tuple[str, float, str]]] = {}
        steps: dict[str, float] = {}         # 正在等模型的那一步 → 开始时刻

        def on_event(type_: str, data: dict) -> None:
            tid = trace_id or TRACE_ID.get() or self.new_trace_id()
            psid = parent_span_id if parent_span_id is not None else SPAN_ID.get()
            if type_ == "step_start":
                steps[f"step:{data.get('step')}"] = time.perf_counter()
            elif type_ == "step_end":
                name = f"step:{data.get('step')}"
                self.record_span("step", name, trace_id=tid, parent_span_id=psid,
                                 duration_ms=(time.perf_counter() - steps.pop(name, time.perf_counter())) * 1000.0,
                                 attrs={"prompt_tokens": data.get("prompt_tokens") or 0})
            elif type_ == "agent_end":       # 被中断或模型出错：没等到结果的步骤和工具也记下来，不然轨迹里就像没发生过
                for name, t0 in steps.items():
                    self.record_span("compaction" if name == "compact" else "step", name, trace_id=tid, parent_span_id=psid, status="cancelled",
                                     duration_ms=(time.perf_counter() - t0) * 1000.0)
                for name, stack in active_tools.items():
                    for sid, t0, args_preview in stack:
                        self.record_span("tool", name, trace_id=tid, parent_span_id=psid, span_id=sid, status="cancelled",
                                         duration_ms=(time.perf_counter() - t0) * 1000.0, attrs={"args": args_preview})
                steps.clear()
                active_tools.clear()
            elif type_ == "tool_blocked":
                self.record_span("tool", str(data.get("name") or "unknown"), trace_id=tid, parent_span_id=psid, status="blocked",
                                 attrs={"args": json.dumps(data.get("args") or {}, ensure_ascii=False)[:160],
                                        "preview": str(data.get("reason") or "")[:160]})
            elif type_ == "tool_start":
                tname = str(data.get("name") or "unknown")
                args_preview = json.dumps(data.get("args") or {}, ensure_ascii=False)[:160]
                sid = self.new_span_id()
                active_tools.setdefault(tname, []).append((sid, time.perf_counter(), args_preview))
            elif type_ == "tool_end":
                tname = str(data.get("name") or "unknown")
                stack = active_tools.get(tname)
                if stack:
                    sid, t0, args_preview = stack.pop()
                    dur = (time.perf_counter() - t0) * 1000.0
                else:
                    sid, dur, args_preview = self.new_span_id(), 0.0, ""
                is_err = bool(data.get("is_error"))
                res_first = (str(data.get("result") or "").strip().splitlines() or [""])[0][:160]
                self.record_span(
                    "tool",
                    tname,
                    trace_id=tid,
                    parent_span_id=psid,
                    span_id=sid,
                    status="error" if is_err else "ok",
                    duration_ms=dur,
                    error=res_first if is_err else None,
                    attrs={"args": args_preview, "preview": res_first},
                )
            elif type_ == "compaction":
                steps["compact"] = time.perf_counter()
            elif type_ == "compaction_end":
                error = data.get("error")
                self.record_span("compaction", "compact", trace_id=tid, parent_span_id=psid, status="error" if error else "ok", error=error,
                                 duration_ms=(time.perf_counter() - steps.pop("compact", time.perf_counter())) * 1000.0,
                                 attrs={k: data.get(k) for k in ("tokens_before", "tokens_after")})
            elif type_ == "steered":
                self.record_span(
                    "steered", "steer", trace_id=tid, parent_span_id=psid,
                    attrs={"text": str(data.get("text") or "")[:120]},
                )
            elif type_ == "hook_error":
                self.record_span(
                    "error", f"hook:{data.get('where')}", trace_id=tid, parent_span_id=psid,
                    status="error", error=str(data.get("error") or ""),
                )

        return on_event

    # ---------------- 查询与报告 ----------------
    @staticmethod
    def _read_jsonl(path: Path, limit: int) -> list[dict]:
        if not path.is_file():
            return []
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        out = []
        for raw in lines[-limit:]:
            if not raw.strip():
                continue
            try:
                out.append(json.loads(raw))
            except Exception:
                continue
        return out

    def read_spans(self, limit: int = 500) -> list[dict]:
        return self._read_jsonl(self.trace_path, limit)

    def all_spans(self) -> list[dict]:
        """留着的全部 span，包括轮转出去的那一份（两份合计最多约 10 MB）。"""
        return [s for p in (self.trace_path.with_name(self.trace_path.name + ".1"), self.trace_path)
                for s in self._read_jsonl(p, 10 ** 9)]

    def get_trace(self, trace_id: str) -> list[dict]:
        return [s for s in self.all_spans() if s.get("trace_id") == trace_id]

    def trace_logs(self, trace_id: str, limit: int = 10) -> list[dict]:
        """这次执行期间的告警和报错日志。"""
        return [e for e in self._read_jsonl(self.events_path, 10 ** 9)
                if e.get("trace_id") == trace_id and e.get("level") in ("WARNING", "ERROR", "CRITICAL")][-limit:]

    def recent_traces(self, limit: int = 10) -> list[dict]:
        spans = self.read_spans(limit=1000)
        by_tid: dict[str, list[dict]] = {}
        order: list[str] = []
        for s in spans:
            tid = s.get("trace_id")
            if not tid:
                continue
            if tid not in by_tid:
                by_tid[tid] = []
                order.append(tid)
            by_tid[tid].append(s)

        summaries = []
        for tid in reversed(order[-limit:]):
            group = by_tid[tid]
            roots = [s for s in group if s.get("parent_span_id") is None]
            root = roots[0] if roots else group[0]
            errs = [s for s in group if s.get("status") == "error"]
            summaries.append({
                "trace_id": tid,
                "iso": root.get("iso", ""),
                "kind": root.get("kind", ""),
                "name": root.get("name", ""),
                "status": "error" if errs else root.get("status", "ok"),
                "duration_ms": root.get("duration_ms", 0.0),
                "spans": len(group),
                "errors": len(errs),
            })
        return summaries

    def recent_errors(self, limit: int = 15) -> list[dict]:
        items: list[dict] = []
        for s in self.read_spans(limit=1000):
            if s.get("status") == "error":
                items.append({
                    "source": "trace",
                    "iso": s.get("iso", ""),
                    "trace_id": s.get("trace_id", ""),
                    "name": f"{s.get('kind')}:{s.get('name')}",
                    "msg": s.get("error") or "error",
                })
        for ev in self._read_jsonl(self.events_path, limit=1000):
            if ev.get("level") in ("WARNING", "ERROR", "CRITICAL"):
                items.append({
                    "source": "log",
                    "iso": ev.get("ts", ""),
                    "trace_id": ev.get("trace_id", ""),
                    "name": f"{ev.get('level')}:{ev.get('logger')}",
                    "msg": ev.get("exc") or ev.get("msg", ""),
                })
        items.sort(key=lambda x: x.get("iso", ""), reverse=True)
        return items[:limit]

    def format_report(self, arg: str = "") -> str:
        sub = arg.strip()
        if sub == "errors":
            errs = self.recent_errors(limit=15)
            if not errs:
                return "最近没有记录到错误或告警。"
            lines = ["最近错误与告警（按时间倒序）："]
            for e in errs:
                tid = f" [{e['trace_id']}]" if e.get("trace_id") else ""
                first = str(e["msg"]).strip().splitlines()[0][:160]
                lines.append(f"- {e['iso'][:19]} ({e['source']}){tid} {e['name']} -> {first}")
            return "\n".join(lines)
        if sub:
            spans = self.get_trace(sub)
            if not spans:
                return f"找不到 trace {sub}。"
            lines = [f"Trace {sub}（共 {len(spans)} 个 span）："]
            for s in spans:
                err = f" | ERR: {s['error']}" if s.get("error") else ""
                lines.append(f"- {s['iso'][11:19]} [{s['kind']}] {s['name']} status={s['status']} {s['duration_ms']}ms{err}")
            return "\n".join(lines)
        traces = self.recent_traces(limit=10)
        if not traces:
            return "暂无执行 trace 记录。"
        lines = ["最近执行 Trace（用 `/trace <trace_id>` 看详情，`/trace errors` 看报错汇总）："]
        for t in traces:
            err_tag = f" ✗{t['errors']}" if t["errors"] else ""
            lines.append(
                f"- {t['trace_id']} {t['iso'][5:19]} [{t['kind']}] {t['name']} "
                f"{t['status']} {t['duration_ms']}ms ({t['spans']} spans{err_tag})"
            )
        return "\n".join(lines)
