"""飞书渠道：长连接（WebSocket）收消息和卡片回调，不需要公网 IP。OpenClaw 的飞书插件默认也是这个模式。

开放平台需要做的配置（以控制台当前界面为准）：
  1. 创建企业自建应用，开启“机器人”能力，拿到 App ID / App Secret。
  2. “事件与回调”里把订阅方式选成“使用长连接接收”，订阅 im.message.receive_v1；
     “回调配置”同样选长连接，订阅 card.action.trigger（卡片按钮回调）。
  3. 开通发消息、读单聊消息相关的权限，发布版本。
  4. 绑定自己：在桌面端（首启向导或设置页）生成 6 位配对码，在飞书里单聊发给机器人（D70 ④，pairing.py）。
     老办法仍然可用：把自己的 open_id 填进 FEISHU_OWNER_OPEN_ID。

坑：lark-oapi 的 ws 客户端在 import 时拿了一个模块级事件循环（lark_oapi/ws/client.py 顶部的 loop），
start() 用它 run_until_complete。如果它拿到的恰好是我们主线程里正在跑的循环，就会报
“This event loop is already running”。所以在自己的线程里新建一个循环，替换掉模块里的那个再启动。
它也没有停下来的办法：stop() 让那个循环停住，线程自己收尾。循环是模块变量，所以一个进程里同时只能有一条连接，
改设置重连时新线程要等旧线程收完（_slot）。
"""
import asyncio
import contextlib
import importlib
import inspect
import json
import logging
import threading
import urllib.error
import urllib.request
from collections import deque

from ...personal import card_actions, cards
from ...personal.channels import Inbound
from ...personal.telemetry import mute_console

log = logging.getLogger("myagent.feishu")
LABELS = {"once": "已允许一次", "task": "本任务内总是允许", "deny": "已拒绝"}
MAX_CARD_CHARS = 3000
ACK_SECONDS = 2.5       # 飞书等 3 秒，超过就当没收到、过会儿重投
_slot = threading.Lock()


class FeishuChannel:
    name = "feishu"
    keeps_cards = True

    def __init__(self, app_id, app_secret, owner_open_id=None, *, pairing=None, on_pair=None, domain="https://open.feishu.cn"):
        self.app_id, self.app_secret, self.owner, self.domain = app_id, app_secret, owner_open_id, domain
        self.pairing, self.on_pair = pairing, on_pair      # 配对期间收到 6 位数字就交给 on_pair(发送者, 文本)
        self.ws_loop, self.closing = None, False
        self.pending: dict[str, asyncio.Future] = {}
        self.words: dict[str, dict] = {}            # 换过按钮文字的审批：点了以后弹的那句也跟着换
        self.seen = deque(maxlen=500)   # 飞书可能重复投递同一事件：按 message_id 去重

    @property
    def remote(self) -> bool:
        """绑定了主人才算手机入口：没绑定时发不出去，主动消息和审批要走别的渠道。"""
        return self.owner is not None

    async def reachable(self) -> bool:
        """连不连得上飞书：只看有没有回应，不管回应什么。断网、校园网要重新登录时都是 False。"""
        def ping() -> bool:
            try:
                urllib.request.urlopen(self.domain, timeout=8).close()
            except urllib.error.HTTPError:
                return True
            except Exception:
                return False
            return True
        return await asyncio.to_thread(ping)

    async def start(self, gateway):
        self.gateway, self.loop = gateway, asyncio.get_running_loop()
        lark = await asyncio.to_thread(importlib.import_module, "lark_oapi")      # 要两三秒，别让别的渠道跟着等
        mute_console("Lark")
        self.api = lark.Client.builder().app_id(self.app_id).app_secret(self.app_secret).domain(self.domain).build()
        handler = (lark.EventDispatcherHandler.builder("", "")
                   .register_p2_im_message_receive_v1(self._on_message)
                   .register_p2_card_action_trigger(self._on_card)
                   .build())
        self.ws = lark.ws.Client(self.app_id, self.app_secret, event_handler=handler, log_level=lark.LogLevel.WARNING, domain=self.domain)
        self.ws.on_reconnecting = self._on_ws_reconnecting
        self.ws.on_reconnected = self._on_ws_reconnected
        threading.Thread(target=self._run_ws, daemon=True, name="feishu-ws").start()

    def _on_ws_reconnecting(self):
        log.warning("飞书 WebSocket 正在重连")
        self.gateway.tracer.record_span("ws", "feishu:reconnecting", status="warning")

    def _on_ws_reconnected(self):
        log.info("飞书 WebSocket 重连成功")
        self.gateway.tracer.record_span("ws", "feishu:reconnected", status="ok")

    def _run_ws(self):
        import lark_oapi.ws.client as ws_client
        with _slot:
            loop = self.ws_loop = ws_client.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                if not self.closing:
                    self.ws.start()
            except Exception:
                if not self.closing:
                    log.exception("飞书 WebSocket 线程异常退出")
            finally:
                self._close_ws(loop)

    def _close_ws(self, loop):
        try:
            tasks = asyncio.all_tasks(loop)
            for t in tasks:
                t.cancel()
            loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            loop.run_until_complete(asyncio.wait_for(self.ws._disconnect(), 5))
        except Exception:
            log.warning("飞书 WebSocket 没有正常断开", exc_info=True)
        finally:
            loop.close()

    async def stop(self):
        self.closing = True
        if self.ws_loop is not None:
            self.ws._auto_reconnect = False        # 正在连的时候停下，SDK 会当成断线、接着重连
            with contextlib.suppress(RuntimeError):      # 线程已经自己收完了
                self.ws_loop.call_soon_threadsafe(self.ws_loop.stop)

    # ---------- 以下两个回调运行在 SDK 线程里：只解析、校验，然后把结果交回主循环 ----------
    def _on_message(self, data):
        msg, sender = data.event.message, data.event.sender.sender_id.open_id
        if msg.message_id in self.seen:
            return
        if msg.chat_type != "p2p":
            return  # 只认主人的单聊。群聊和陌生人的消息是不可信输入，这个项目不处理
        text = json.loads(msg.content).get("text", "").strip() if msg.message_type == "text" else None
        if text and self.pairing is not None and self.pairing.looks_like_code(text):
            self.loop.call_soon_threadsafe(self.on_pair, sender, text)      # 核对在主循环里做，这里只转交
        elif self.owner is None:
            log.warning("收到未绑定用户的飞书消息；在桌面端生成配对码，再在飞书里发给机器人即可绑定")
        elif sender != self.owner:
            return
        elif text is None:
            asyncio.run_coroutine_threadsafe(self.send("暂时只支持文字消息。"), self.loop)
        elif text:
            self._hand_over(Inbound(self.name, text, source_id=msg.message_id))
        self.seen.append(msg.message_id)

    def _hand_over(self, item: Inbound):
        """等网关存好了再返回（D97）：返回就等于告诉飞书“收到了”，它不会再投。没存好就抛出去，飞书过一会儿会重投；
        那时如果其实已经存过，网关按 source_id 认得出来。"""
        async def submit():
            self.gateway.submit(item)
        asyncio.run_coroutine_threadsafe(submit(), self.loop).result(timeout=ACK_SECONDS)

    def _answer(self, fut, value: dict, choice: str):
        if not fut.done():
            fut.set_result(choice)
        else:                            # 刚好到时间的那一下点的：算过后才批准的
            self._run_card(value)

    def _on_card(self, data):
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
        say = lambda text, type_="info": P2CardActionTriggerResponse({"toast": {"type": type_, "content": text}})
        value = data.event.action.value or {}
        if data.event.operator.open_id != self.owner:
            return say("无权操作", "error")
        kind = value.get("kind") or ("approval" if "approval_id" in value else "")
        if kind == "approval":
            choice = value.get("choice", "deny")
            fut = self.pending.get(value.get("approval_id", ""))
            if fut:
                self.loop.call_soon_threadsafe(self._answer, fut, dict(value), choice)
                return say(self.words.get(value.get("approval_id"), {}).get(choice) or LABELS.get(choice, "已处理"))
            self.loop.call_soon_threadsafe(self._run_card, dict(value))       # 那一轮已经结束了，或者网关重启过（D97）
            return say("收到，正在处理")
        toast = card_actions.toast(self.gateway, kind, value.get("action", ""))
        if toast is None:
            return say("已收到")
        self.loop.call_soon_threadsafe(self._run_card, dict(value), bool(toast))      # 不阻塞飞书的 3 秒回调窗口：先弹一句，处理交回主循环
        return say(toast or "收到，正在处理")

    def _run_card(self, value: dict, quiet: bool = False):
        """弹 toast 时还不知道结果的，办完补一句。quiet：toast 已经说清楚了，除非结果里说还要多讲一句（tell）。"""
        try:
            res = self.gateway.on_card_action(value, self.name)
            if inspect.isawaitable(res):
                self.gateway.spawn(self._card_done(res), name="ext_card")
                return
            if quiet and not (isinstance(res, dict) and res.get("tell")):
                return
            text = card_actions.describe(res)
        except Exception as e:
            log.exception("处理卡片按钮失败：%s", value.get("kind"))
            text = f"处理失败：{type(e).__name__}"
        self.gateway.spawn(self.reply(text), name="ext_card")

    async def _card_done(self, res):
        try:
            text = card_actions.describe(await res)
        except Exception as e:                  # 网关记过日志了
            text = f"处理失败：{type(e).__name__}"
        await self.reply(text)

    # ---------- 发送 ----------
    def _create(self, msg_type: str, content: dict):
        from lark_oapi.api.im.v1 import CreateMessageRequest, CreateMessageRequestBody
        body = (CreateMessageRequestBody.builder().receive_id(self.owner).msg_type(msg_type)
                .content(json.dumps(content, ensure_ascii=False)).build())
        req = CreateMessageRequest.builder().receive_id_type("open_id").request_body(body).build()
        resp = self.api.im.v1.message.create(req)
        if not resp.success():
            # 必须抛出去：调用方（cron 推送 / 早报）要靠这个失败来决定「没发出去」，否则会在日志外被静默吞掉
            raise RuntimeError(f"飞书发送失败 code={resp.code} msg={resp.msg}")

    async def _markdown(self, text: str, title: str | None = None):
        """用卡片里的 markdown 元素发，手机上看得清楚；太长就拆成几张卡片。"""
        for i in range(0, max(len(text), 1), MAX_CARD_CHARS):
            card = cards.card(title if i == 0 else None, text[i:i + MAX_CARD_CHARS] or " ")
            await asyncio.to_thread(self._create, "interactive", card)

    async def reply(self, text):
        await self._markdown(text)

    async def send(self, text):
        await self._markdown(text, title="主动提醒")

    async def send_card(self, card: dict, text_fallback: str = ""):
        await asyncio.to_thread(self._create, "interactive", {k: v for k, v in card.items() if k != "local"})

    async def ask_approval(self, req):
        fut = self.loop.create_future()
        self.pending[req.id], self.words[req.id] = fut, req.labels
        buttons = [("允许一次", "once", "primary")]
        if req.allow_task_grant:
            buttons.append(("本任务内总是允许", "task", "default"))
        buttons = [(req.labels.get(choice, label), choice, style) for label, choice, style in [*buttons, ("拒绝", "deny", "danger")]]
        card = cards.card(f"需要审批：{req.tool}", [*([cards.md(req.preface[:1000])] if req.preface else []), cards.md(f"```\n{req.summary}\n```")],
                          *(cards.button(label, style, kind="approval", approval_id=req.id, choice=choice) for label, choice, style in buttons),
                          template="orange")
        try:
            await asyncio.to_thread(self._create, "interactive", card)
            return await fut
        finally:
            self.pending.pop(req.id, None)
            self.words.pop(req.id, None)
