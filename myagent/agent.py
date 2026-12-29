"""Agent 循环（async）：调用模型 → 执行工具 → 把结果写回 → 再调用，直到模型不再调用工具。

和同步版相比只多了三件事：
1. steering：run 进行中收到的新消息进 inbox，在下一个 step 开始前写进日志（Pi 的 steering）。
2. 两个新扩展点：before_run（记忆召回，结果写进 user 消息并落日志）、run_end（登记后台记忆抽取）。
3. 取消：/stop 会 cancel 运行 run 的 Task，CancelledError 和同步版的 KeyboardInterrupt 一样要补齐 tool 结果。
"""
import asyncio
import contextvars
import inspect
import json

from .compaction import compact, estimate_tokens
from .progress import PROGRESS
from .tools import External, ToolError


# 当前这一轮 run 属于哪个会话、用户消息落在日志第几条（D74 ⑦）。内核只负责设，钩子和工具（比如召回日志）
# 读它把记录对到具体某一轮；同一个 Task 里的工具调用都看得到，run 结束就复位。
CURRENT_RUN = contextvars.ContextVar("current_run", default=None)
# 正在处理的是哪一个工具调用（编号）：审批要把“等用户点头的那一步”记下来，程序重启之后还对得上（D97）
CURRENT_CALL = contextvars.ContextVar("current_call", default=None)


class Later(str):
    """before_tool 钩子返回它：这一步先不做，但不是被拒绝（比如等用户批准）。内容原样给模型看，不算出错。"""


class Said(str):
    """用户插进来的一句话，另外带着要一起落进日志的附加字段（比如收件箱编号）。别处当普通字符串用。"""
    meta: dict = {}


async def maybe_await(x):
    return await x if inspect.isawaitable(x) else x


def error_text(e: Exception) -> str:
    """工具抛出来的错，写成给模型看的话。"""
    if isinstance(e, ToolError):
        return str(e)
    return f"参数错误: {e}" if isinstance(e, TypeError) else f"{type(e).__name__}: {e}"      # TypeError：参数名 / 类型不对


class Agent:
    def __init__(self, llm, tools, session, system_prompt, *,
                 max_steps=50, reserve_tokens=16_000, keep_tokens=20_000, name="main"):
        self.llm, self.tools, self.session, self.name = llm, tools, session, name
        self.max_steps, self.reserve_tokens, self.keep_tokens = max_steps, reserve_tokens, keep_tokens
        self.hooks = {"event": [], "before_run": [], "before_tool": [], "after_tool": [], "run_end": []}
        self.last_prompt_tokens = 0
        self.inbox: list[str] = []      # steering：run 进行中到达的用户消息
        self.unanswered: list[str] = [] # 已经插进日志、但模型还没回过一条完整回复的 steering 消息
        self.hold_inbox = False         # 用户中断且渠道能退回输入框时由网关设：取消时不把 inbox 写进日志，留给 take_unanswered
        self.running = False
        self.leaving = False            # 程序要关了、不是用户不想做了：取消时不收尾，重启后接着跑（D97）
        self.perform = lambda tool, args: tool.call(**args)     # 真正执行一步；网关换成会记“做完了没有”的那个（personal/steps.py）
        self.run_state: dict = {}       # 本次 run 的临时状态：起点、是否接触过不可信内容
        self.set_system_prompt(system_prompt)

    # ---- 扩展点 ----
    def on(self, name, fn):
        self.hooks[name].append(fn)

    def emit(self, type_, **data):
        for fn in self.hooks["event"]:
            fn(type_, data)

    # ---- 上下文 ----
    def set_system_prompt(self, text: str):
        """system prompt 也是模型可见内容：变了就记一条事件，resume 时能还原当时的版本。"""
        if self.session.system_prompt() != text:
            self.session.append("system_prompt", text=text)
        self.system_prompt = text

    def context(self) -> list[dict]:
        return [{"role": "system", "content": self.system_prompt}] + self.session.messages()

    async def maybe_compact(self, force=False):
        """压不成不能让用户这句话答不了：记下来，原样往下走，下一轮再试（这一轮不再试，免得每一步都白花一次）。"""
        used = max(self.last_prompt_tokens, estimate_tokens(self.context()))
        if not force and (used <= self.llm.context_window - self.reserve_tokens or self.run_state.get("compact_failed")):
            return
        self.emit("compaction", tokens_before=used)
        error = None
        try:
            if await compact(self.llm, self.session, self.keep_tokens, turn=self.run_state.get("start")):
                self.last_prompt_tokens = 0
        except Exception as e:
            error = f"{type(e).__name__}: {e}"
            self.run_state["compact_failed"] = True
        self.emit("compaction_end", tokens_before=used, tokens_after=estimate_tokens(self.context()), error=error)

    def steer(self, text: str, **meta):
        """meta：和 run 的 meta 一样，跟着这句话落进日志。"""
        said = Said(text)
        said.meta = meta
        self.inbox.append(said)

    def drain_inbox(self):
        """只在 step 边界调用：此时上一批 tool_call 都已有结果，插入 user 消息不会拆散配对。"""
        while self.inbox:
            text = self.inbox.pop(0)
            meta = getattr(text, "meta", {})
            self.session.add_message({"role": "user", "content": text}, **meta, raw=text, steered=True)
            self.unanswered.append(text)
            self.emit("steered", text=text, meta=meta)

    def take_unanswered(self) -> list[str]:
        """取走这一轮里用户插的、还没得到回应的话（12-22 issue：Esc 中断后这些消息就消失了）。
        已经插进日志的也算：用户看到的是“发出去了、没人理、输入框也空了”。重发会在日志里多一条，比丢掉好。"""
        texts, self.unanswered, self.inbox = self.unanswered + self.inbox, [], []
        self.hold_inbox = False
        return texts

    # ---- 主循环 ----
    async def run(self, user_text: str, *, from_user: bool = True, meta: dict | None = None, calls=(), since: int | None = None) -> str:
        """from_user=False 用于 cron / heartbeat 这类系统发起的 run：不记 raw，记忆抽取不会把它当成用户原话。
        meta：随用户消息一起落进日志的附加字段（比如消息来自哪个渠道），不进模型上下文。
        calls：请求模型之前先做这几步，由代码定（比如用户事后批准的那一步），日志里和模型自己发起的一样。
        since：接着跑日志里从第 since 个事件开始、没跑完的那一轮（程序被强行结束过）。那句话已经在日志里，不再写一遍。"""
        self.running = True
        self.run_state = {"start": len(self.session.events) if since is None else since,
                          "tainted": since is not None and any(e.get("external") for e in self.session.events[since:])}
        self.unanswered, self.hold_inbox = [], False
        run_token = CURRENT_RUN.set({"session": self.session.path.name, "turn": self.run_state["start"], "agent": self.name})
        try:
            if since is None:
                prefix = ""
                for fn in self.hooks["before_run"]:  # 记忆召回：写进 user 消息，跟着日志走，system prompt 保持稳定
                    prefix += (await maybe_await(fn(user_text))) or ""
                content = f"{prefix}\n\n{user_text}" if prefix else user_text
                extra = {**(meta or {}), "raw": user_text} if from_user else {}
                self.session.add_message({"role": "user", "content": content}, **extra)
            schemas = [t.schema() for t in self.tools.values()]
            self.emit("agent_start", meta=meta or {})
            if calls:
                if not self.session.open_calls:      # 接着跑的那几步已经在日志里，只差结果
                    self.session.add_message({"role": "assistant", "content": None, "tool_calls": list(calls)})
                await self.run_tools(calls)
            for step in range(1, self.max_steps + 1):
                self.drain_inbox()
                await self.maybe_compact()
                self.emit("step_start", step=step)
                reply = await self.llm.stream(self.context(), schemas,
                                              on_delta=lambda kind, text: self.emit("delta", kind=kind, text=text))
                self.last_prompt_tokens = reply.prompt_tokens or 0
                self.emit("step_end", step=step, prompt_tokens=self.last_prompt_tokens)
                # 读过外部内容的这一轮，回复打上 tainted：整理经历时只留占位。之后几轮，原文还在上下文里，回复可能又讲到它：
                # 打上 after_external，照常记，但注明（D92）
                mark = "tainted" if self.run_state["tainted"] else "after_external" if self.session.holds_external() else None
                self.session.add_message(reply.message, **({mark: True} if mark else {}))
                self.unanswered.clear()     # 模型看过这些话之后给出了完整的一步，不算没人理
                calls = reply.message.get("tool_calls") or []
                if not calls:
                    if self.inbox:  # 收尾时又来了新消息：不结束，下一个 step 先处理它
                        if reply.message.get("content"):  # 这段回答用户还没看到，渠道要先发出去
                            self.emit("interim_reply", text=reply.message["content"])
                        continue
                    return reply.message.get("content") or ""
                await self.run_tools(calls, truncated=reply.finish_reason == "length")
            return f"[达到 max_steps={self.max_steps} 上限，已停止]"
        except asyncio.CancelledError:
            if not self.hold_inbox:
                self.drain_inbox()  # 用户在 /stop 之前发的话也是原话，留在日志里给记忆抽取
            raise
        finally:
            CURRENT_RUN.reset(run_token)
            self.running = False
            self.emit("agent_end")
            for fn in self.hooks["run_end"] if not self.leaving else ():  # 必须是同步函数，只负责登记后台任务；取消时也要执行
                try:
                    fn(self, self.run_state["start"])
                except Exception as e:  # 记忆系统出错不能影响对话
                    self.emit("hook_error", where="run_end", error=repr(e))

    async def run_tools(self, calls, truncated=False):
        pending = list(calls)
        started = False
        try:
            while pending:
                call = pending[0]
                external = False
                if truncated:  # 输出被 max_tokens 截断：参数可能残缺，一律不执行
                    result, is_error = "上一条回复被输出长度上限截断，参数可能不完整。请重新发起这个调用。", True
                elif started and self.inbox:
                    # 用户插话了：已经开始的工具跑完，还没开始的跳过，让模型看到新消息后重新决定（OpenClaw 的做法）
                    result, is_error = "已跳过：用户发来了新消息，请先处理。", True
                else:
                    result, is_error, external = await self.execute(call)
                    started = True
                self.record(call, result, is_error, external)
                pending.pop(0)
        except (asyncio.CancelledError, KeyboardInterrupt):
            # 不变量：每个 tool_call 都必须有对应的 tool 结果，否则下次请求 provider 会报 400。
            # 程序要关了就先空着：重启后知道停在哪一步；不接着做的话，写下一条消息之前也会补上（Session.append）
            for call in pending if not self.leaving else ():
                self.record(call, "用户中断了执行", True)
            raise

    async def execute(self, call) -> tuple[str, bool, bool]:
        """(结果, 是不是出错, 里面有没有外部内容)。"""
        name = call["function"]["name"]
        tool = self.tools.get(name)
        if tool is None:
            return f"未知工具 {name}。可用工具: {', '.join(self.tools)}", True, False
        try:
            args = json.loads(call["function"]["arguments"] or "{}")
        except json.JSONDecodeError as e:
            return f"参数不是合法 JSON（{e}），请修正后重试", True, False
        token = CURRENT_CALL.set(call["id"])
        try:
            for hook in self.hooks["before_tool"]:
                reason = await maybe_await(hook(tool, args))  # 审批可能要等飞书卡片，所以允许 async
                if reason:
                    self.emit("tool_blocked", name=name, args=args, reason=reason)
                    return (reason, False, False) if isinstance(reason, Later) else (f"调用被拦截: {reason}", True, False)
            self.emit("tool_start", name=name, args=args)
            shown = PROGRESS.set(lambda **data: self.emit("tool_progress", name=name, **data))   # 只给人看，不进日志
            try:
                result, is_error = await self.perform(tool, args), False
            except Exception as e:  # 工具崩溃也不能让循环崩溃（CancelledError 不是 Exception，会继续往上抛）
                result, is_error = error_text(e), True
            finally:
                PROGRESS.reset(shown)
        finally:
            CURRENT_CALL.reset(token)
        external = not is_error and (tool.untrusted or isinstance(result, External))
        if external:
            self.run_state["tainted"] = True  # 这一轮的回复不进长期记忆；写记忆要不要审批看整段对话，见 personal/autonomy.py
        for hook in self.hooks["after_tool"]:
            result = await maybe_await(hook(tool, args, result))
        self.emit("tool_end", name=name, result=result, is_error=is_error)
        return result, is_error, external

    def record(self, call, result, is_error, external=False, **meta):
        content = f"[ERROR] {result}" if is_error else result
        self.session.add_message({"role": "tool", "tool_call_id": call["id"], "content": content}, **({"external": True} if external else {}), **meta)