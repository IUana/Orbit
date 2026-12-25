"""影子流量（shadow）：complete() 的同一个请求再发给候选服务一份，只写日志，真实结果照旧用主模型的。

用途：在真实后台流量上评估候选模型 / 推理服务（比如本机的 Fugue），又不污染记忆库。默认关闭，环境变量：
  {prefix}_SHADOW             名字=base_url，逗号分隔多个，比如
                              BG_LLM_SHADOW=orig=http://127.0.0.1:8080/v1,stamp_last=http://127.0.0.1:8081/v1
  {prefix}_SHADOW_MODEL       发给影子服务的 model 字段，默认 shadow
  {prefix}_SHADOW_MAX_TOKENS  默认 1024；不传的话有的服务默认只生成 256 个 token，长 JSON 会被截断
  SHADOW_LOG                  日志路径（JSONL，含完整 messages，有隐私，别提交），默认 ~/.myagent-shadow/shadow.jsonl
名字叫 stamp_last 的目标会先把「今天是 …。」挪到第一条消息末尾再发（量时间戳位置对前缀缓存的影响），其他名字原样转发。

影子请求在自己的线程和事件循环里跑：主调用开始时就发出，到达时间和真实流量一致；主调用结束后两边结果合成一行日志。
影子失败、超时、积压都只写日志，绝不影响主调用。"""
import asyncio
import concurrent.futures
import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from pathlib import Path

log = logging.getLogger("myagent.shadow")

MAX_PENDING = 64           # 在途的影子记录超过这个数就跳过新的，影子服务挂住时不会无限堆积
PRIMARY_WAIT = 900         # 秒：主调用迟迟不结束时，影子记录最多等这么久就照样落盘
_STAMP = re.compile(r"今天是 [^。\n]*。")


def parse_targets(spec) -> dict:
    """"orig=http://a/v1,stamp_last=http://b/v1" -> {"orig": "http://a/v1", ...}；格式不对的项忽略。"""
    out = {}
    for item in (spec or "").split(","):
        name, sep, url = item.partition("=")
        if sep and name.strip() and url.strip():
            out[name.strip()] = url.strip().rstrip("/")
    return out


def stamp_last(messages: list) -> list:
    """把第一条消息里的「今天是 …。」挪到这条消息末尾（和 Fugue 的 0002 补丁对 facts.py 做的改动一样）。
    没有时间戳就原样返回。不改动传入的列表。"""
    out = [dict(m) for m in messages]
    content = out[0].get("content") if out else None
    if isinstance(content, str):
        m = _STAMP.search(content)
        if m:
            out[0]["content"] = content[:m.start()] + content[m.end():] + "\n\n" + m.group(0)
    return out


TRANSFORMS = {"stamp_last": stamp_last}


def _jsonable(o):
    """json.dumps 的兜底：openai 的 usage 是 pydantic 对象，测试里是 SimpleNamespace。"""
    if hasattr(o, "model_dump"):
        return o.model_dump(exclude_none=True)
    return vars(o) if hasattr(o, "__dict__") else str(o)


def parse_json(text: str) -> dict:
    """模型偶尔会在 JSON 外面包一层 ```json 代码块，先剥掉再解析。"""
    text = text.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else ""
        text = text.rsplit("```", 1)[0]
    return json.loads(text)


def _json_ok(text):
    try:
        return isinstance(parse_json(text or ""), dict)
    except ValueError:
        return False


class _Worker:
    """所有 Shadow 共用的后台线程和事件循环。和调用方的事件循环无关，
    所以调用方 asyncio.run 跑完就关掉循环时，影子请求也不会被一起取消。"""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.pending = 0
        self.cond = threading.Condition()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="llm-shadow").start()

    def acquire(self) -> bool:
        with self.cond:
            if self.pending >= MAX_PENDING:
                return False
            self.pending += 1
            return True

    def release(self):
        with self.cond:
            self.pending -= 1
            self.cond.notify_all()

    def wait_idle(self, timeout) -> bool:
        with self.cond:
            return self.cond.wait_for(lambda: self.pending == 0, timeout)


_worker = None
_worker_lock = threading.Lock()


def _get_worker() -> _Worker:
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = _Worker()
        return _worker


def wait_idle(timeout=30.0) -> bool:
    """等所有在途的影子记录落盘（测试和一次性脚本用）。超时返回 False。"""
    return _worker is None or _worker.wait_idle(timeout)


class ShadowCall:
    """一次 complete() 对应的影子记录。主调用结束时调 done()，只能调一次，多调的忽略。"""

    def __init__(self):
        self.t0 = time.monotonic()
        self.primary = concurrent.futures.Future()

    def done(self, *, text=None, usage=None, error=None):
        try:
            result = {"latency_ms": round((time.monotonic() - self.t0) * 1000), "text": text,
                      "usage": usage, "error": error}
            if not self.primary.done():
                self.primary.set_result(result)
        except Exception:
            log.exception("影子记录收主调用结果失败（不影响主调用）")


class Shadow:
    """一组影子目标。OpenAICompatLLM 按自己的 prefix 用 from_env 创建，没配就是 None。"""

    def __init__(self, targets: dict, *, prefix="LLM", primary_model="", model="shadow", max_tokens=1024,
                 log_path=None, timeout=600.0):
        self.targets = targets
        self.prefix = prefix
        self.primary_model = primary_model
        self.model = model
        self.max_tokens = max_tokens
        self.log_path = Path(log_path or Path.home() / ".myagent-shadow" / "shadow.jsonl").expanduser()
        self.timeout = timeout
        self._client = None        # httpx.AsyncClient，只在影子线程里创建和使用

    @classmethod
    def from_env(cls, prefix: str, primary_model=""):
        targets = parse_targets(os.environ.get(f"{prefix}_SHADOW"))
        if not targets:
            return None
        return cls(targets, prefix=prefix, primary_model=primary_model,
                   model=os.environ.get(f"{prefix}_SHADOW_MODEL") or "shadow",
                   max_tokens=int(os.environ.get(f"{prefix}_SHADOW_MAX_TOKENS") or 1024),
                   log_path=os.environ.get("SHADOW_LOG"))

    def begin(self, messages, *, json_mode=False, caller=""):
        """主调用开始前调用：立刻把影子请求发出去，返回 ShadowCall。跳过或出错时返回 None。"""
        try:
            snapshot = json.loads(json.dumps(messages, ensure_ascii=False))  # 调用方之后可能改 messages
            worker = _get_worker()
            if not worker.acquire():
                log.warning("在途的影子请求已有 %d 个，跳过这一次", MAX_PENDING)
                return None
            call = ShadowCall()
            rec = {"id": uuid.uuid4().hex[:12], "ts": time.strftime("%Y-%m-%dT%H:%M:%S"), "prefix": self.prefix,
                   "caller": caller, "proc": Path(sys.argv[0]).name if sys.argv else "", "json_mode": json_mode,
                   "messages": snapshot}
            try:
                asyncio.run_coroutine_threadsafe(self._run(worker, call, rec), worker.loop)
            except Exception:
                worker.release()
                raise
            return call
        except Exception:
            log.exception("发出影子请求失败（不影响主调用）")
            return None

    async def _run(self, worker, call, rec):
        try:
            if self._client is None:
                import httpx
                self._client = httpx.AsyncClient(timeout=self.timeout, trust_env=False)  # 影子目标是本机服务，不走系统代理
            names = list(self.targets)
            results = await asyncio.gather(*(self._one(n, rec["messages"], rec["json_mode"]) for n in names))
            try:
                primary = await asyncio.wait_for(asyncio.wrap_future(call.primary), PRIMARY_WAIT)
            except asyncio.TimeoutError:
                primary = {"error": f"主调用 {PRIMARY_WAIT}s 内没有结束"}
            rec["primary"] = {"model": self.primary_model, **primary}
            rec["shadow"] = dict(zip(names, results))
            if rec["json_mode"]:
                for r in [rec["primary"], *rec["shadow"].values()]:
                    r["json_ok"] = _json_ok(r.get("text")) if r.get("text") is not None else None
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.log_path, "a", encoding="utf-8") as f:   # 只有影子线程写，一次写一整行
                f.write(json.dumps(rec, ensure_ascii=False, default=_jsonable) + "\n")
        except Exception:
            log.exception("影子记录失败（不影响主调用）")
        finally:
            worker.release()

    async def _one(self, name, messages, json_mode) -> dict:
        url = self.targets[name]
        transform = TRANSFORMS.get(name)
        body = {"model": self.model, "messages": transform(messages) if transform else messages,
                "max_tokens": self.max_tokens}
        if json_mode:
            body["response_format"] = {"type": "json_object"}
        out = {"url": url}
        t0 = time.monotonic()
        try:
            r = await self._client.post(f"{url}/chat/completions", json=body,
                                        headers={"X-Priority": "background", "Authorization": "Bearer shadow"})
            out["status"] = r.status_code
            if r.status_code != 200:
                out["error"] = r.text[:500]
            else:
                data = r.json()
                choice = (data.get("choices") or [{}])[0]
                out["text"] = (choice.get("message") or {}).get("content")
                out["finish_reason"] = choice.get("finish_reason")
                out["usage"] = data.get("usage")
                if "timings" in data:          # Fugue / llama-server 才有
                    out["timings"] = data["timings"]
        except Exception as e:
            out["error"] = f"{type(e).__name__}: {e}"[:500]
        out["latency_ms"] = round((time.monotonic() - t0) * 1000)
        return out
