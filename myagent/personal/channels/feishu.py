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
"""
import asyncio
import json
import logging
import threading
from collections import deque

from ..telemetry import silence_lark_console_logger
from . import Inbound

log = logging.getLogger("myagent.feishu")
LABELS = {"once": "已允许一次", "task": "本任务内总是允许", "deny": "已拒绝"}
FEEDBACK_TOASTS = {
    "to_read": "已加入待读",
    "deep_read": "后台深读中…",
    "not_interested": "已标记不感兴趣",
    "useful": "已记录：有用",
    "useless": "已记录：无用",
    "accept": "好的",
    "dismiss": "这几天不再提",
    "undo": "已撤销",
    "right": "已标：对",
    "wrong": "已标：错",
    "unclear": "已标：看不出来",
}
MAX_CARD_CHARS = 3000


class FeishuChannel:
    name = "feishu"

    def __init__(self, app_id, app_secret, owner_open_id=None):
        self.app_id, self.app_secret, self.owner = app_id, app_secret, owner_open_id
        self.pending: dict[str, asyncio.Future] = {}
        self.seen = deque(maxlen=500)   # 飞书可能重复投递同一事件：按 message_id 去重

    async def start(self, gateway):
        import lark_oapi as lark
        silence_lark_console_logger()
        self.gateway, self.loop = gateway, asyncio.get_running_loop()
        self.api = lark.Client.builder().app_id(self.app_id).app_secret(self.app_secret).build()
        handler = (lark.EventDispatcherHandler.builder("", "")
                   .register_p2_im_message_receive_v1(self._on_message)
                   .register_p2_card_action_trigger(self._on_card)
                   .build())
        self.ws = lark.ws.Client(self.app_id, self.app_secret, event_handler=handler, log_level=lark.LogLevel.WARNING)
        if hasattr(self.ws, "on_reconnecting"):
            self.ws.on_reconnecting = self._on_ws_reconnecting
        if hasattr(self.ws, "on_reconnected"):
            self.ws.on_reconnected = self._on_ws_reconnected
        threading.Thread(target=self._run_ws, daemon=True, name="feishu-ws").start()

    def _on_ws_reconnecting(self):
        log.warning("飞书 WebSocket 正在重连")
        tracer = getattr(self.gateway, "tracer", None)
        if tracer is not None:
            tracer.record_span("ws", "feishu:reconnecting", status="warning")

    def _on_ws_reconnected(self):
        log.info("飞书 WebSocket 重连成功")
        tracer = getattr(self.gateway, "tracer", None)
        if tracer is not None:
            tracer.record_span("ws", "feishu:reconnected", status="ok")

    def _run_ws(self):
        import lark_oapi.ws.client as ws_client
        ws_client.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(ws_client.loop)
        try:
            self.ws.start()
        except Exception:
            log.exception("飞书 WebSocket 线程异常退出")

    # ---------- 以下两个回调运行在 SDK 线程里：只解析、校验，然后把结果交回主循环 ----------
    def _on_message(self, data):
        msg, sender = data.event.message, data.event.sender.sender_id.open_id
        if msg.message_id in self.seen:
            return
        self.seen.append(msg.message_id)
        if msg.chat_type == "p2p" and msg.message_type == "text":
            text = json.loads(msg.content).get("text", "").strip()
            pairing = getattr(self.gateway, "pairing", None)
            if pairing is not None and pairing.looks_like_code(text):
                # 配对窗口内的 6 位数字一律交给网关核对（D70 ④），核对在主循环里做，这里只转交
                self.loop.call_soon_threadsafe(self.gateway.on_pair_attempt, self.name, sender, text)
                return
        if self.owner is None:
            log.warning("收到未绑定用户的飞书消息；在桌面端生成配对码，再在飞书里发给机器人即可绑定")
            return
        if sender != self.owner or msg.chat_type != "p2p":
            return  # 只认主人的单聊。群聊和陌生人的消息是不可信输入，这个项目不处理
        if msg.message_type != "text":
            asyncio.run_coroutine_threadsafe(self.send("暂时只支持文字消息。"), self.loop)
            return
        text = json.loads(msg.content).get("text", "").strip()
        if text:
            self.loop.call_soon_threadsafe(self.gateway.submit, Inbound(self.name, text))

    def _on_card(self, data):
        from lark_oapi.event.callback.model.p2_card_action_trigger import P2CardActionTriggerResponse
        value = data.event.action.value or {}
        if data.event.operator.open_id != self.owner:
            return P2CardActionTriggerResponse({"toast": {"type": "error", "content": "无权操作"}})
        kind = value.get("kind") or ("approval" if "approval_id" in value else "")
        if kind == "approval":
            choice = value.get("choice", "deny")
            fut = self.pending.get(value.get("approval_id", ""))
            if fut:
                self.loop.call_soon_threadsafe(lambda: fut.done() or fut.set_result(choice))
            return P2CardActionTriggerResponse({"toast": {"type": "info", "content": LABELS.get(choice, "已处理")}})
        if kind in ("brief_feedback", "vault_preview", "path_preview", "suggestion", "config_undo",
                    "goal_preview", "decision_preview", "judgment_preview", "judgment_mark"):
            # 不阻塞飞书 3 秒回调窗口：立即交回事件循环处理并返 toast
            handler = {"path_preview": self._path_card, "judgment_preview": self._judgment_card, "judgment_mark": self._mark_card}.get(kind, self.gateway.on_card_action)
            self.loop.call_soon_threadsafe(handler, dict(value))
            action = value.get("action", "")
            toast = FEEDBACK_TOASTS.get(action, "已处理")
            return P2CardActionTriggerResponse({"toast": {"type": "info", "content": toast}})
        return P2CardActionTriggerResponse({"toast": {"type": "info", "content": "已收到"}})

    def _path_card(self, value: dict):
        """确认路径可能同时建了学习目标、也可能没建成（D77 ⑥），toast 说不清，补发一条说明。"""
        res = self.gateway.on_card_action(value)
        if isinstance(res, dict) and (res.get("id") or res.get("reason")):
            from ..vault.paths import describe_commit
            self.gateway._spawn(self.reply(describe_commit(res)), name="path_card")

    def _judgment_card(self, value: dict):
        """判断要跑几十秒，也可能因为卡片改过而没开始（D81）：点了之后补一句现在是什么情况。"""
        res = self.gateway.on_card_action(value)
        if isinstance(res, dict) and (res.get("judging") or res.get("reason")):
            from ..judgments import describe_start
            self.gateway._spawn(self.reply(describe_start(res)), name="judgment_card")

    def _mark_card(self, value: dict):
        """标预测（D81 J5）：一般有 toast 就够了；没标成、或者因此收回了放权，要补一句。"""
        res = self.gateway.on_card_action(value)
        if isinstance(res, dict) and res.get("tell"):
            self.gateway._spawn(self.reply(res["text"]), name="mark_card")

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
            card = {"config": {"wide_screen_mode": True},
                    "elements": [{"tag": "markdown", "content": text[i:i + MAX_CARD_CHARS] or " "}]}
            if title and i == 0:
                card["header"] = {"title": {"tag": "plain_text", "content": title}}
            await asyncio.to_thread(self._create, "interactive", card)

    async def reply(self, text):
        await self._markdown(text)

    async def send(self, text):
        await self._markdown(text, title="主动提醒")

    async def send_card(self, card: dict, text_fallback: str = ""):
        await asyncio.to_thread(self._create, "interactive", card)

    async def ask_approval(self, req):
        fut = self.loop.create_future()
        self.pending[req.id] = fut
        buttons = [("允许一次", "once", "primary")]
        if req.allow_task_grant:
            buttons.append(("本任务内总是允许", "task", "default"))
        buttons.append(("拒绝", "deny", "danger"))
        card = {"config": {"wide_screen_mode": True},
                "header": {"title": {"tag": "plain_text", "content": f"需要审批：{req.tool}"}, "template": "orange"},
                "elements": ([{"tag": "markdown", "content": req.preface[:1000]}] if req.preface else []) +
                            [{"tag": "markdown", "content": f"```\n{req.summary}\n```"},
                             {"tag": "action", "actions": [
                                 {"tag": "button", "text": {"tag": "plain_text", "content": label}, "type": kind,
                                  "value": {"kind": "approval", "approval_id": req.id, "choice": choice}}
                                 for label, choice, kind in buttons]}]}
        try:
            await asyncio.to_thread(self._create, "interactive", card)
            return await fut
        finally:
            self.pending.pop(req.id, None)

    async def stop(self):
        pass