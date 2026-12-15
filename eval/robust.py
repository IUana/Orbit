"""评测专用的模型 / embedding 包装：限流时退避重试，最终失败记到当前题目上。

为什么需要：网关的 RPM 限额是按分钟算的，openai 客户端默认只重试 2 次、间隔很短，扛不过一个限流窗口。
更麻烦的是 ours 的后台记忆任务会吞掉异常（不变量 6：记忆失败不能影响对话），只写一条 ERROR 日志——
评测里这等于“记忆没写进去，题照样答、照样判”，会把限流算成系统答错。所以失败要按题记账，有失败的题记成 error。

按题记账用 ContextVar：asyncio.create_task 会复制当前 context，所以 ours 里 spawn 出来的后台任务也记到同一题上。
只在评测里用，不改线上 llm.py / embed.py 的行为。
"""
import asyncio
import contextvars

_FAILS: contextvars.ContextVar[list | None] = contextvars.ContextVar("eval_fails", default=None)


def track() -> list:
    """在当前任务里开一个失败记录本，返回它；之后这个任务（及其派生任务）里最终失败的调用都会追加进来。"""
    fails: list = []
    _FAILS.set(fails)
    return fails


def _rate_limited(e: Exception) -> bool:
    return type(e).__name__ == "RateLimitError" or "429" in str(e)


class Robust:
    """包住带 complete() 或 embed() 的对象；其它属性原样透传。"""

    def __init__(self, inner, *, attempts: int = 6, base: float = 20.0, sleep=asyncio.sleep):
        self._inner, self._attempts, self._base, self._sleep = inner, attempts, base, sleep

    def __getattr__(self, name):
        return getattr(self._inner, name)

    async def complete(self, *a, **kw):
        return await self._call(self._inner.complete, *a, **kw)

    async def embed(self, *a, **kw):
        return await self._call(self._inner.embed, *a, **kw)

    async def stream(self, *a, **kw):
        # 测验判分评测（D67）要看主模型的工具调用，走的是 stream()
        return await self._call(self._inner.stream, *a, **kw)

    async def _call(self, fn, *a, **kw):
        for i in range(self._attempts):
            try:
                return await fn(*a, **kw)
            except Exception as e:
                if _rate_limited(e) and i < self._attempts - 1:
                    await self._sleep(self._base * (i + 1))   # 20s、40s……跨过一分钟的限流窗口
                    continue
                fails = _FAILS.get()
                if fails is not None:
                    fails.append(f"{type(e).__name__}: {str(e)[:120]}")
                raise
