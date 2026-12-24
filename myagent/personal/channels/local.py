"""本机渠道（D55）：常驻网关开一个只听 127.0.0.1 的 TCP 端口，`pa`（TUI / 子命令）作为客户端连上来。

协议：每行一条 UTF-8 JSON。
    客户端 → 网关：hello{token, client, proto} · input{text, if_busy?, id?}（D82：if_busy = steer | queue | interrupt）· approval{id, choice} · card_action{card, index}
                   · stop · status · shutdown · ping
                   · settings_get · settings_set{changes} · config_file_get{name} · config_file_set{name, text}
                     · wizard_state · wizard_test_chat{provider, api_key, model?, base_url?} · wizard_test_embedding{同上}
                     · wizard_save_models{chat, embedding?} · wizard_modules{modules} · wizard_profile{answers, confirm, keywords?}
                     · wizard_test_feishu{app_id, app_secret} · wizard_save_feishu{同上} · wizard_feishu_pair · wizard_feishu_status
                     · wizard_finish · kb_overview · kb_spot{id} · kb_graph
                     · profile_overview · profile_spot{id} · profile_calendar（D70：都可带 req，回复原样带回）
                     · home（D79）· memory_graph（D78）· trace_overview{show, routine, limit} · trace_detail{id}（D82），都只读
    网关 → 客户端：welcome{name, commands, status, features} · delta / tool_start / tool_progress{name, text, percent} / tool_end / compaction · interim · reply{text, running?}（running = 这是任务跑着时某条命令的回复，任务还没结束）
                   · queued{texts}（排队中的消息）· turn_started{id}（排队的那条开始处理了）
                   · approval_request{id, tool, summary, allow_task_grant} · card{id, title, text, buttons}
                   · card_result{card, text} · proactive{text, source, mirror} · input_returned{texts}（中断后退回输入框）
                   · notice{text} · status{...} · error{text} · bye
                   · settings{env_file, groups, missing, files} · settings_result{changed, restart, overridden}
                   · config_file{name, exists, text, label, restart} · config_file_result{name, restart}
                   · wizard{step, done, missing, providers, modules, feishu_configured, profile_done, questions}
                   · wizard_test{what, ok, models?, dim?, error?} · wizard_saved{changed, restart, overridden} · wizard_profile{...}
                   · wizard_pair{running, code?, expires_at?, ttl?, hint?, bound?, pairing?}
                   · kb_overview{root, exists, counts, spots} · kb_spot{id, title, level, retention, text, events} · kb_graph{nodes, edges}
                   · profile_overview{core, study, life, visibility} · profile_spot{events, prereqs} · profile_calendar{configured, days, error?}（D76，只读）
                   · home{items} · memory_graph{layers, spaces, nodes, links}（D78，只读）
                   · trace_overview{traces, hidden, more} · trace_detail{…}（D82 执行轨迹页，只读）

为什么每条连接都是网关里一个独立渠道（名字 local:N）：Gateway 按 origin 渠道回复、转发流式事件、发审批，
连接就是渠道之后，“回复和审批只发给发起的那条连接”不用额外记账，审批答复也只能从这条连接回来（D55 ③）。

安全边界（D55 ③）：
- token 每次启动重新生成，写在 PA_HOME/gateway.json；只听 127.0.0.1。
- coding sub-agent 运行期间拒绝新连接：它的 shell 和用户同权限，读得到 token，不能让它连上来替用户点“允许”。
- 连接断开时未答的审批按拒绝处理。
同用户进程本来就能直接改 memory.db，这层防护针对的是“借接口绕过审批”，不是操作系统级隔离。
"""
import asyncio
import hmac
import json
import logging
import os
import secrets
import time
from pathlib import Path

from . import Inbound

log = logging.getLogger("myagent.local")

PROTO = 1
FEATURES = ["if_busy"]      # 客户端据此判断能不能让用户选“打断 / 排队”：连着更新前的网关时退回以前的插话
MAX_LINE = 1 << 20
HELLO_TIMEOUT = 5.0
FORWARD_EVENTS = {"delta", "tool_start", "tool_progress", "tool_end", "compaction"}
SETTINGS_REQUESTS = {"settings_get", "settings_set", "config_file_get", "config_file_set"}   # D70 设置页 / 向导


def state_path(home: Path) -> Path:
    return Path(home) / "gateway.json"


def _dump(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def card_parts(card: dict) -> tuple[str, str, list[dict]]:
    """飞书卡片 → (标题, 正文, [{label, value}])。卡片 JSON 是各模块自己拼的，这里只认用到的几种元素。"""
    title = str(((card.get("header") or {}).get("title") or {}).get("content") or "")
    body, buttons = [], []

    def walk(el):
        if isinstance(el, list):
            for x in el:
                walk(x)
            return
        if not isinstance(el, dict):
            return
        tag = el.get("tag")
        if tag == "markdown":
            body.append(str(el.get("content") or ""))
        elif tag == "div" and isinstance(el.get("text"), dict):
            body.append(str(el["text"].get("content") or ""))
        elif tag == "button" and isinstance(el.get("value"), dict):
            label = str((el.get("text") or {}).get("content") or "按钮")
            buttons.append({"label": label, "value": el["value"]})
        for key in ("elements", "actions", "columns", "fields"):
            if key in el:
                walk(el[key])

    walk(card.get("elements") or [])
    return title, "\n\n".join(b for b in body if b), buttons


def describe_card_result(value: dict, res) -> str:
    """按钮执行结果 → 给用户看的一句话。"""
    kind, action = value.get("kind"), value.get("action")
    if res is None:
        return "找不到这份草稿（可能已经处理过或过期了）。"
    if isinstance(res, dict) and "discarded" in res:
        return "已丢弃。" if res["discarded"] else "这份草稿已经处理过了。"
    if kind == "vault_preview" and value.get("preview_type") == "skill":
        return f"Skill 已{'启用' if action == 'accept' else '暂不启用'}。"
    if kind == "vault_preview" and isinstance(res, dict):
        if res.get("written"):
            return f"已写入 Vault：{res.get('rel_path') or res.get('path')}"
        reason = {"no_vault": "没有配置 PA_VAULT", "discarded": "草稿已被丢弃",
                  "not_reviewable": "不是可复习的概念"}.get(res.get("reason"), res.get("reason") or "未知原因")
        return f"没有写入（{reason}）。"
    if kind == "config_undo" and isinstance(res, dict):
        if res.get("undone"):
            return f"已撤销：{res['label']}改回 {res['value']}。"
        return f"{res.get('label', '这项设置')}之后又改过了，没有撤销。"
    if kind == "suggestion" and isinstance(res, dict):
        return f"好，开始：{res['command']}" if res.get("suggestion") == "accepted" else "好，这几天不再提。"
    if kind == "path_preview" and isinstance(res, dict):
        from ..vault.paths import describe_commit
        return describe_commit(res)
    if kind == "goal_preview" and isinstance(res, dict):
        if res.get("id"):
            return f"目标已开始：{res['id']} {res.get('goal', '')}"
        return f"没有建成目标（{res.get('reason') or '已经处理过了'}）。"
    if kind == "decision_preview" and isinstance(res, dict):
        if res.get("id"):
            return f"已记下决定 #{res['id']}：{res.get('conclusion', '')}"
        return "这份决定预览已经处理过了。"
    if kind == "judgment_mark" and isinstance(res, dict):
        return res["text"]
    if kind == "judgment_preview" and isinstance(res, dict):
        from ..judgments import describe_start
        return describe_start(res)
    if kind == "trip_preview" and isinstance(res, dict):
        return f"已存为行程 {res.get('id', '')}：{res.get('goal', '')}".rstrip("：")
    if kind == "dream_proposal" and isinstance(res, dict):
        return f"已采纳 {res.get('count', 0)} 条画像提议，下一轮对话生效。"
    if kind == "brief_feedback":
        return "已记录反馈。"
    return "已处理。"


class LocalConn:
    """一条客户端连接 = 网关里的一个渠道。"""

    def __init__(self, server: "LocalServer", name: str, writer: asyncio.StreamWriter, client: str):
        self.server, self.name, self.writer, self.client = server, name, writer, client
        self.closed = False
        self.cards_before_reply = client == "cmd"   # orbit cmd / ask 收到 reply 就断开，卡片排在后面会收不到
        self.pending: dict[str, asyncio.Future] = {}
        self.cards: dict[str, list[dict]] = {}   # 发出去还没点的卡片：编号 → 各按钮的 value
        self.card_seq = 0
        self.tasks: set[asyncio.Task] = set()    # 这条连接上慢请求的任务（比如下载日历），断线时一起取消

    async def start(self, gateway):
        pass

    def spawn(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def write(self, obj: dict):
        """同步写入缓冲区：on_event 是同步回调，用同步写保证事件顺序。连接断了就静默丢弃。"""
        if self.closed:
            return
        try:
            self.writer.write(_dump(obj))
        except (ConnectionError, RuntimeError):
            self.closed = True

    async def flush(self):
        if self.closed:
            return
        try:
            await self.writer.drain()
        except (ConnectionError, RuntimeError):
            self.closed = True

    def on_event(self, type_, data):
        if type_ in FORWARD_EVENTS:
            self.write({"type": type_, **data})

    async def interim(self, text):
        self.write({"type": "interim", "text": text})
        await self.flush()

    async def reply(self, text):
        # 任务跑着的时候也能发斜杠命令，它的回复不代表任务结束：不标出来，客户端会把还在跑的工具和待答的审批一起收掉
        gw = self.server.gateway
        running = gw.busy() and gw.origin == self.name and asyncio.current_task() is not gw.main_task
        self.write({"type": "reply", "text": text, **({"running": True} if running else {})})
        self.write({"type": "status", **gw.status_snapshot()})
        await self.flush()

    def queue_changed(self, texts: list[str]):
        self.write({"type": "queued", "texts": texts})

    def turn_started(self, ref: str):
        self.write({"type": "turn_started", "id": ref})

    async def send_refs(self, session: str, turn: int, count: dict):
        """D74 ⑦：刚才那一轮参考了几条记忆。桌面端挂在这一轮最后一条回复下面；TUI 不认识这个类型，忽略。"""
        self.write({"type": "refs", "session": session, "turn": turn, **count})
        await self.flush()

    async def return_input(self, texts: list[str]):
        """用户按 Esc 中断时还没得到回应的插话：还给客户端，放回输入框（12-22 issue）。"""
        self.write({"type": "input_returned", "texts": texts})
        await self.flush()

    async def send(self, text):
        self.write({"type": "proactive", "text": text, "source": "direct", "mirror": False})
        await self.flush()

    async def send_card(self, card: dict, text_fallback: str = ""):
        """确认卡片（D64）：把飞书卡片拆成 标题 / 正文 / 按钮 发给客户端，显示在对话流里。

        按钮的 value（预览 id、accept / discard）只留在网关这边，客户端回传的是“卡片编号 + 第几个按钮”：
        这样连上来的客户端只能点网关真的发给它的按钮，伪造不了别的预览 id 或 Skill 审批。"""
        title, body, buttons = card_parts(card)
        self.card_seq += 1
        cid = f"c{self.card_seq}"
        if buttons:
            self.cards[cid] = [b["value"] for b in buttons]
        self.write({"type": "card", "id": cid, "title": title, "text": body or text_fallback,
                    "fallback": text_fallback, "buttons": [b["label"] for b in buttons]})
        await self.flush()

    def card_action(self, cid: str, index) -> dict | None:
        """取出要执行的按钮 value；一张卡片只能点一次（再点返回 None）。"""
        values = self.cards.get(cid)
        if values is None or not isinstance(index, int) or not 0 <= index < len(values):
            return None
        del self.cards[cid]
        return values[index]

    async def ask_approval(self, req):
        if self.closed:
            return "deny"
        fut = asyncio.get_running_loop().create_future()
        self.pending[req.id] = fut
        self.write({"type": "approval_request", "id": req.id, "tool": req.tool, "summary": req.summary,
                    "allow_task_grant": req.allow_task_grant})
        await self.flush()
        try:
            return await fut
        finally:
            self.pending.pop(req.id, None)

    def answer(self, approval_id: str, choice: str):
        fut = self.pending.get(approval_id)
        if fut is not None and not fut.done():
            fut.set_result(choice if choice in ("once", "task") else "deny")

    def close(self):
        self.closed = True
        for fut in self.pending.values():   # 断线：没答的审批一律按拒绝
            if not fut.done():
                fut.set_result("deny")
        for task in list(self.tasks):
            task.cancel()
        try:
            self.writer.close()
        except Exception:
            pass

    async def stop(self):
        self.close()


class LocalServer:
    """注册成网关的 "local" 渠道：负责监听、鉴权、广播；没有客户端连着时 send() 报错，让网关别把消息记成已发。"""
    name = "local"

    def __init__(self, home: Path, port: int = 0):
        self.home, self.port = Path(home), port
        self.token = secrets.token_urlsafe(32)
        self.gateway = None
        self.server: asyncio.base_events.Server | None = None
        self.conns: dict[str, LocalConn] = {}
        self.counter = 0

    # ---------- 生命周期 ----------
    async def start(self, gateway):
        self.gateway = gateway
        self.server = await asyncio.start_server(self._handle, "127.0.0.1", self.port, limit=MAX_LINE)
        self.port = self.server.sockets[0].getsockname()[1]
        state = {"pid": os.getpid(), "port": self.port, "token": self.token, "proto": PROTO, "started_at": time.time()}
        path = state_path(self.home)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state), encoding="utf-8")
        tmp.replace(path)
        log.info("本机渠道已监听 127.0.0.1:%d", self.port)

    async def stop(self):
        for conn in list(self.conns.values()):
            conn.write({"type": "bye"})
            await conn.flush()
            conn.close()
        if self.server is not None:
            self.server.close()
        path = state_path(self.home)
        try:   # 只删自己写的那份：别把新起的网关的状态文件删掉
            if path.is_file() and json.loads(path.read_text(encoding="utf-8")).get("pid") == os.getpid():
                path.unlink()
        except (OSError, ValueError):
            pass

    # ---------- 广播 ----------
    def _live(self) -> list[LocalConn]:
        return [c for c in self.conns.values() if not c.closed]

    async def _broadcast(self, obj: dict, *, exclude: str | None = None):
        for c in self._live():
            if c.name != exclude and c.client == "tui":
                c.write(obj)
                await c.flush()

    labels_source = True      # send 可以带来源：客户端据此写“判断”还是“提醒”

    async def send(self, text, source: str = "direct"):
        """网关把 local 当作主动消息的投递渠道（没配飞书）时走这里。"""
        if not any(c.client == "tui" for c in self._live()):
            raise RuntimeError("没有在线的 CLI 客户端")
        await self._broadcast({"type": "proactive", "text": text, "source": source, "mirror": False})

    async def reply(self, text):   # 不会被当作 origin 用；保留接口完整
        await self.send(text)

    async def mirror(self, text: str, source: str):
        """主动消息已经发到飞书：CLI 在线时同步显示一份（D55 ⑤），不占配额、不报错。"""
        await self._broadcast({"type": "proactive", "text": text, "source": source, "mirror": True})

    async def relay(self, role: str, text: str, via: str):
        """D71 ⑤：别的渠道（飞书）上的一轮对话转给本机交互客户端：桌面端显示成带“飞书”标签的气泡，
        TUI 只显示一行提示（D55 ⑤ 的行为不变）。不转流式片段，只转用户原话和最终回复。"""
        await self._broadcast({"type": "relay", "role": role, "text": text, "via": via})

    async def notice(self, text: str, *, exclude: str | None = None):
        await self._broadcast({"type": "notice", "text": text}, exclude=exclude)

    async def push_status(self):
        await self._broadcast({"type": "status", **self.gateway.status_snapshot()})

    # ---------- 连接处理 ----------
    def _prune(self):
        """断开的连接如果不是正在运行的 run 的 origin，就从网关的渠道表里摘掉。
        收件箱里还有排队消息时先不摘：那些消息可能来自这条连接，处理时还要找得到它（回复会被静默丢弃）。"""
        gw = self.gateway
        if not gw.inbox.empty() or gw.followups:
            return
        for name, c in list(self.conns.items()):
            if c.closed and not (gw.busy() and gw.origin == name):
                self.conns.pop(name, None)
                gw.channels.pop(name, None)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        gw = self.gateway
        try:
            line = await asyncio.wait_for(reader.readline(), HELLO_TIMEOUT)
            hello = json.loads(line or b"{}")
        except (asyncio.TimeoutError, ValueError, ConnectionError, asyncio.LimitOverrunError):
            writer.close()
            return
        if hello.get("type") != "hello" or not hmac.compare_digest(str(hello.get("token", "")), self.token):
            writer.write(_dump({"type": "error", "text": "token 不对：网关可能重启过，请重新连接"}))
            await _safe_drain(writer)
            writer.close()
            return
        if gw.coder_running():
            writer.write(_dump({"type": "error", "text": "coding sub-agent 正在运行，暂不接受新连接（审批请在飞书或原来的窗口里处理）"}))
            await _safe_drain(writer)
            writer.close()
            return
        self._prune()
        self.counter += 1
        name = f"local:{self.counter}"
        # desktop（D70 Electron 壳）和 TUI 一样是常驻的交互客户端：也要收主动消息和提示
        conn = LocalConn(self, name, writer, "tui" if hello.get("client") in ("tui", "desktop") else "cmd")
        self.conns[name] = conn
        gw.channels[name] = conn
        conn.write({"type": "welcome", "name": name, "proto": PROTO, "commands": gw.command_catalog(), "features": FEATURES,
                    "status": gw.status_snapshot()})
        await conn.flush()
        try:
            while not conn.closed:
                try:
                    raw = await reader.readline()
                except (ConnectionError, asyncio.LimitOverrunError, ValueError):
                    break
                if not raw:
                    break
                try:
                    msg = json.loads(raw)
                except ValueError:
                    conn.write({"type": "error", "text": "无法解析的消息"})
                    continue
                await self._dispatch(conn, msg)
        finally:
            conn.close()
            self._prune()

    async def _reply_profile(self, conn: LocalConn, msg: dict):
        conn.write(await self.gateway.profile_request(msg))
        await conn.flush()

    async def _reply_trace(self, conn: LocalConn, msg: dict):
        conn.write(await self.gateway.trace_request(msg))
        await conn.flush()

    async def _dispatch(self, conn: LocalConn, msg: dict):
        gw = self.gateway
        kind = msg.get("type")
        if kind == "input":
            text = str(msg.get("text") or "").strip()
            if not text:
                return
            if not text.startswith("/") and gw.busy() and gw.origin != conn.name:
                where = "飞书上" if gw.origin == "feishu" else "另一个窗口里"
                conn.write({"type": "error", "text": f"{where}有任务在运行，等它结束再发（斜杠命令不受影响）"})
                await conn.flush()
                return
            mode = msg.get("if_busy")
            gw.submit(Inbound(conn.name, text, if_busy=mode if mode in ("queue", "interrupt") else "steer",
                              ref=str(msg.get("id") or "")[:40]))
        elif kind == "approval":
            conn.answer(str(msg.get("id") or ""), str(msg.get("choice") or "deny"))
        elif kind == "card_action":
            cid = str(msg.get("card") or "")
            value = conn.card_action(cid, msg.get("index"))
            if value is None:
                text = "这张卡片已经处理过了（或者网关重启过）。可以改用卡片里提示的 confirm / discard 命令。"
            else:
                try:
                    text = describe_card_result(value, gw.on_card_action(value))
                except Exception as e:      # 比如草稿已被清理：告诉用户，连接不断
                    log.exception("处理卡片按钮失败：%s", value)
                    text = f"处理失败：{e}"
            conn.write({"type": "card_result", "card": cid, "text": text})
            await conn.flush()
        elif kind == "stop":
            if gw.busy() and gw.origin == conn.name:   # 只能停自己发起的 run
                gw.stop_run()
        elif kind == "status":
            conn.write({"type": "status", **gw.status_snapshot()})
            await conn.flush()
        elif kind == "shutdown":
            conn.write({"type": "bye"})
            await conn.flush()
            gw.shutdown()
        elif kind == "ping":
            conn.write({"type": "pong"})
            await conn.flush()
        elif kind in SETTINGS_REQUESTS:
            conn.write(gw.settings_request(msg))
            await conn.flush()
        elif isinstance(kind, str) and kind.startswith("kb_"):
            conn.write(gw.kb_request(msg))
            await conn.flush()
        elif kind in ("history", "history_sessions"):
            conn.write(gw.history_request(msg))
            await conn.flush()
        elif isinstance(kind, str) and (kind.startswith("tasks_") or kind in ("permission_set", "home")):
            conn.write(await gw.tasks_request(msg))
            await conn.flush()
        elif kind in ("goals_overview", "goal_detail", "goal_action"):     # D73 ⑰ 目标页
            conn.write(await gw.goals_request(msg))
            await conn.flush()
        elif kind in ("judgments_overview", "judgment_detail", "judgment_action"):         # D81 ⑭ 判断页
            conn.write(gw.judgments_request(msg))
            await conn.flush()
        elif kind in ("trace_overview", "trace_detail"):                                   # D82 执行轨迹页（只读）
            conn.spawn(self._reply_trace(conn, msg))         # 要读几 MB 的轨迹文件：另起任务，不挡后面的消息
        elif kind in ("memory_overview", "memory_action", "memory_refs", "memory_graph"):                  # D74 ④⑦ 记忆页、对话里的记忆引用
            conn.write(await gw.memory_request(msg))
            await conn.flush()
        elif kind in ("profile_overview", "profile_spot"):                                 # D76 我的画像（只读）
            conn.write(await gw.profile_request(msg))
            await conn.flush()
        elif kind == "profile_calendar":      # 要下载日历：另起任务，不挡这条连接后面的消息（比如用户正要发话）
            conn.spawn(self._reply_profile(conn, msg))
        elif kind in ("labels_overview", "labels_set", "labels_undo", "labels_batch"):     # D74 A3 论文标注页
            conn.write(await gw.labels_request(msg))
            await conn.flush()
        elif isinstance(kind, str) and kind.startswith("wizard_"):
            conn.write(await gw.wizard_request(msg))
            await conn.flush()
        elif msg.get("req") is not None:      # 等着回复的请求不能默默丢掉：页面会一直等到超时（12-23，页面比网关新）
            conn.write({"type": "error", "req": msg["req"], "text": f"正在运行的网关不认识这个请求（{kind}），多半是更新后还没重启，重启网关再试"})
            await conn.flush()


async def _safe_drain(writer):
    try:
        await writer.drain()
    except (ConnectionError, RuntimeError):
        pass
