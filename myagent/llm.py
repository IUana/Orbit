"""LLM 层：把 provider 的流式协议翻译成一条完整的 assistant message（async 版）。"""
import asyncio
import json
import logging
import os
import sys
from dataclasses import dataclass, field

from .shadow import Shadow, parse_json

log = logging.getLogger("myagent.llm")


def _report_usage(llm, kind: str, prompt_tokens, completion_tokens, *, estimated=False) -> None:
    """把一次调用的 token 用量交给 on_usage 回调（personal 层挂上去记账）。

    内核只认这个可选回调，不知道谁在记、记到哪里，所以不会反向依赖 personal 层；
    记账失败只写日志，绝不能让一次模型调用因此失败。"""
    cb = getattr(llm, "on_usage", None)
    if cb is None:
        return
    try:
        cb({"model": getattr(llm, "model", "") or "", "kind": kind, "prompt_tokens": int(prompt_tokens or 0),
            "completion_tokens": int(completion_tokens or 0), "estimated": estimated})
    except Exception:
        log.exception("记录 token 用量失败（不影响这次调用）")


@dataclass
class Reply:
    message: dict                      # {"role": "assistant", "content": ..., "tool_calls": [...]}
    finish_reason: str | None          # "stop" | "tool_calls" | "length" | ...
    prompt_tokens: int | None = None   # provider 报告的真实输入 token 数，用于触发压缩


class OpenAICompatLLM:
    """任何兼容 OpenAI Chat Completions 的服务（DeepSeek、Qwen、vLLM、Ollama...）。

    prefix 决定读哪组环境变量：前台对话用 LLM_*，后台的记忆抽取、反思用 BG_LLM_*。
    BG_LLM_* 没配时回退到 LLM_*，所以只配一套也能跑。"""

    shadow = None   # Shadow | None；类属性兜底，绕过 __init__ 构造的对象（测试里有）也能调 complete()
    takes_effort = True

    def __init__(self, model=None, api_key=None, base_url=None, *, prefix="LLM", context_window=128_000):
        from openai import AsyncOpenAI

        def env(key):
            return os.environ.get(f"{prefix}_{key}") or os.environ[f"LLM_{key}"]
        self.model = model or env("MODEL_ID")
        self.client = AsyncOpenAI(api_key=api_key or env("API_KEY"), base_url=base_url or env("BASE_URL"))
        self.context_window = context_window
        self.on_usage = None             # callable(dict)：每次调用结束后报告 token 用量
        self.shadow = Shadow.from_env(prefix, primary_model=self.model)   # 没配 {prefix}_SHADOW 时是 None

    async def stream(self, messages, tools, on_delta=lambda kind, text: None) -> Reply:
        kwargs = dict(model=self.model, messages=messages, stream=True,
                      stream_options={"include_usage": True})
        if tools:
            kwargs["tools"] = tools
        text, calls, finish, usage = [], {}, None, None
        async for chunk in await self.client.chat.completions.create(**kwargs):
            if chunk.usage:
                usage = chunk.usage
            if not chunk.choices:
                continue
            choice = chunk.choices[0]
            delta = choice.delta
            thinking = getattr(delta, "reasoning_content", None)  # DeepSeek 等推理模型的思考流
            if thinking:
                on_delta("thinking", thinking)
            if delta.content:
                text.append(delta.content)
                on_delta("text", delta.content)
            for tc in delta.tool_calls or []:  # tool call 的参数是分片到达的：按 index 拼接
                slot = calls.setdefault(tc.index, {"id": "", "name": "", "arguments": ""})
                if tc.id:
                    slot["id"] = tc.id
                if tc.function and tc.function.name:
                    slot["name"] += tc.function.name
                if tc.function and tc.function.arguments:
                    slot["arguments"] += tc.function.arguments
            if choice.finish_reason:
                finish = choice.finish_reason
        message = {"role": "assistant", "content": "".join(text) or None}
        if calls:
            message["tool_calls"] = [
                {"id": c["id"], "type": "function",
                 "function": {"name": c["name"], "arguments": c["arguments"]}}
                for _, c in sorted(calls.items())
            ]
        if usage:
            _report_usage(self, "stream", usage.prompt_tokens, usage.completion_tokens)
        return Reply(message, finish, usage.prompt_tokens if usage else None)

    async def complete(self, messages, *, json_mode=False, effort=None) -> str:
        """非流式的一次性调用：压缩摘要、记忆抽取、反思都走这里。
        json_mode 要求 prompt 里出现 "json" 字样（DeepSeek 和 OpenAI 都这样规定）。
        effort：思考多少（reasoning_effort：none / low / high），不给就用厂商默认；读长文时默认档的思考能占输出的八九成。
        配了 {prefix}_SHADOW 时，同一个请求还会发给影子服务，只记日志（见 shadow.py）。"""
        call = None
        if self.shadow:
            f = sys._getframe(1)
            call = self.shadow.begin(messages, json_mode=json_mode,
                                     caller=f"{f.f_globals.get('__name__')}.{f.f_code.co_name}")
        try:
            text, usage = await self._complete(messages, json_mode, effort)
        except BaseException as e:
            if call:
                call.done(error=f"{type(e).__name__}: {e}"[:500])
            raise
        if call:
            call.done(text=text, usage=usage)
        return text

    async def _complete(self, messages, json_mode, effort=None):
        kwargs = dict(model=self.model, messages=messages)
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        if effort and self.takes_effort:
            kwargs["reasoning_effort"] = effort
        for attempt in range(3):
            try:
                r = await self.client.chat.completions.create(**kwargs)
            except Exception as e:
                if getattr(e, "status_code", None) != 400 or "reasoning_effort" not in kwargs:
                    raise
                self.takes_effort = False            # 这家或这个模型不认这个参数：去掉重发，以后也不带
                kwargs.pop("reasoning_effort")
                r = await self.client.chat.completions.create(**kwargs)
            if getattr(r, "usage", None):
                _report_usage(self, "complete", r.usage.prompt_tokens, r.usage.completion_tokens)
            if getattr(r, "choices", None):
                return r.choices[0].message.content or "", getattr(r, "usage", None)
            # 有的 OpenAI 兼容网关在限流 / 内容审查时回 200 但不带 choices（R6 跑 LongMemEval 时遇到）：退避后重试
            await asyncio.sleep(2 * (attempt + 1))
        err = getattr(r, "error", None) or getattr(r, "model_extra", None) or {}
        raise RuntimeError(f"模型返回里没有 choices（重试 3 次）：{str(err)[:200]}")


@dataclass
class FakeLLM:
    """测试用：按剧本返回，不联网。

    script 给 stream() 用，completions 给 complete() 用。条目可以是 dict / str，
    也可以是 callable(messages) -> dict | str，用来按请求内容动态应答。
    completions 本身也可以是一个 callable，此时每次 complete() 都调用它。"""
    script: list = field(default_factory=list)
    completions: list | object = None
    context_window: int = 128_000
    seen: list = field(default_factory=list)
    model: str = "fake"
    on_usage: object = None   # 和真模型同一个回调；token 数按字符粗估（estimated=True）

    @staticmethod
    def _estimate(obj) -> int:
        return len(json.dumps(obj, ensure_ascii=False)) // 2

    def _take(self, queue, messages):
        if callable(queue):
            return queue(messages)
        if not queue:
            raise AssertionError("FakeLLM 剧本用完了")
        item = queue.pop(0)
        return item(messages) if callable(item) else item

    async def stream(self, messages, tools, on_delta=lambda kind, text: None) -> Reply:
        self.seen.append(json.loads(json.dumps(messages, ensure_ascii=False)))  # 深拷贝快照
        item = self._take(self.script, messages)
        message = {"role": "assistant", **({"content": item} if isinstance(item, str) else item)}
        finish = message.pop("finish_reason", "tool_calls" if message.get("tool_calls") else "stop")
        if message.get("content"):
            on_delta("text", message["content"])
        _report_usage(self, "stream", self._estimate(messages), self._estimate(message), estimated=True)
        return Reply(message, finish, prompt_tokens=None)

    async def complete(self, messages, *, json_mode=False, effort=None) -> str:
        if self.completions is None:
            return "## Goal\n(fake summary)"
        item = self._take(self.completions, messages)
        out = item if isinstance(item, str) else json.dumps(item, ensure_ascii=False)
        _report_usage(self, "complete", self._estimate(messages), len(out) // 2, estimated=True)
        return out