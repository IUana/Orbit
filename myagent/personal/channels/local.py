"""本机渠道（D55）：常驻网关开一个只听 127.0.0.1 的 TCP 端口，`pa`（TUI / 子命令）作为客户端连上来。

协议：每行一条 UTF-8 JSON。
    客户端 → 网关：hello{token, client, proto} · input{text, if_busy?, id?}（D82：if_busy = steer | queue | interrupt）· approval{id, choice} · card_action{card, index}
                   · ready（页面画好了，可以发卡片和重启前没办完的事）· stop · status · shutdown · ping
                   · settings_get · settings_set{changes} · config_file_get{name} · config_file_set{name, text}
                     · wizard_state · wizard_test_chat{provider, api_key, model?, base_url?} · wizard_test_embedding{同上}
                     · wizard_save_models{chat, embedding?} · wizard_modules{modules} · wizard_profile{answers, confirm, extra?}
                     · wizard_finish · kb_overview · kb_spot{id} · kb_graph
                     · profile_overview · profile_spot{id} · profile_calendar（D70：都可带 req，回复原样带回）
                     · home（D79）· memory_graph（D78）· trace_overview{show, routine, limit} · trace_detail{id}（D82），都只读
    网关 → 客户端：welcome{name, status, features, commands, extensions, names} · catalog{commands, extensions, names}（开关扩展之后） · delta / tool_start / tool_progress{name, text, percent} / tool_end / compaction · interim · reply{text, running?}（running = 这是任务跑着时某条命令的回复，任务还没结束）
                   · received{id}（这条存下来了，D97）· queued{texts}（排队中的消息）· turn_started{id}（排队的那条开始处理了）· recovered{text}（重启前发的这句，现在接着处理）
                   · approval_request{id, tool, summary, allow_task_grant, labels（换掉默认的按钮文字）, aside?（后台的活问的，这一轮结束也不收起）} · approval_closed{id}（不等了，这张收起来）· card{id, title, text, buttons}
                   · card_result{card, text} · proactive{text, source, mirror, via?, missed?}（mirror：已经发到 via 那个渠道，这里是副本；missed：那个渠道没发出去，先在这里给用户看）· input_returned{texts}（中断后退回输入框）
                   · status{...} · error{text} · bye
                   · settings{env_file, groups, extensions, missing, files} · settings_result{changed, applied, later, restart, overridden}（later：正在跑的这轮结束后生效）
                   · config_file{name, exists, text, label} · config_file_result{name}
                   · wizard{step, done, missing, providers, extensions, profile_done, questions, extra_questions}
                   · wizard_test{what, ok, models?, dim?, error?} · wizard_saved{changed, restart, overridden} · wizard_profile{...}
                   · kb_overview{root, exists, counts, spots} · kb_spot{id, title, level, retention, text, events} · kb_graph{nodes, edges}
                   · profile_overview{core, study, life, visibility} · profile_spot{events, prereqs} · profile_calendar{configured, days, error?}（D76，只读）
                   · home{items} · memory_graph{layers, spaces, nodes, links}（D78，只读）
                   · trace_overview{traces, hidden, more} · trace_detail{…}（D82 执行轨迹页，只读）

为什么每条连接都是网关里一个独立渠道（名字 local:N）：Gateway 按 origin 渠道回复、转发流式事件、发审批，
连接就是渠道之后，“回复和审批只发给发起的那条连接”不用额外记账，审批答复也只能从这条连接回来（D55 ③）。

安全边界（D55 ③）：
- token 每次启动重新生成，写在 PA_HOME/gateway.json；只听 127.0.0.1。
- coding sub-agent 运行期间拒绝新连接：它的 shell 和用户同权限，读得到 token，不能让它连上来替用户点“允许”。
- 连接断开时未答的审批：主对话的留着，24 小时内还能点（D97）；编码子 agent 的按拒绝处理。
同用户进程本来就能直接改 memory.db，这层防护针对的是“借接口绕过审批”，不是操作系统级隔离。
"""
import asyncio
import hmac
import inspect
import json
import logging
import os
import secrets
import time
from pathlib import Path

from .. import names
from ..card_actions import describe
from . import Inbound

log = logging.getLogger("myagent.local")

PROTO = 1
# 客户端据此判断：if_busy = 能让用户选“打断 / 排队”，连着更新前的网关时退回以前的插话；
# keeps = 收下的话网关都存着（D97），断开后不用再放回输入框，只放回没收到 received 的
FEATURES = ["if_busy", "keeps"]
MAX_LINE = 1 << 20
HELLO_TIMEOUT = 5.0
FORWARD_EVENTS = {"delta", "tool_start", "tool_progress", "tool_end", "compaction"}


def state_path(home: Path) -> Path:
    return Path(home) / "gateway.json"


async def _persist(fn):
    """改名或删除状态文件。orbit start / stop 每 0.3 秒读它一次，正好撞上时 Windows 会拒绝：等一下再试。
    以前撞上就算了，文件留在那里，orbit stop 会白等 20 秒（2026-12-25 冒烟时发现）。"""
    for _ in range(20):
        try:
            return fn()
        except PermissionError:
            await asyncio.sleep(0.05)
    return fn()


def _dump(obj) -> bytes:
    return (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")


def card_parts(card: dict) -> tuple[str, str, list[dict]]:
    """飞书卡片 → (标题, 正文, [{label, value, primary}])。卡片 JSON 是各模块自己拼的，这里只认用到的几种元素。"""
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
            buttons.append({"label": label, "value": el["value"], "primary": el.get("type") == "primary"})
        for key in ("elements", "actions", "columns", "fields"):
            if key in el:
                walk(el[key])

    walk(card.get("elements") or [])
    return title, "\n\n".join(b for b in body if b), buttons


class LocalConn:
    """一条客户端连接 = 网关里的一个渠道。"""

    def __init__(self, server: "LocalServer", name: str, writer: asyncio.StreamWriter, client: str):
        self.server, self.name, self.writer, self.client = server, name, writer, client
        self.closed = self.ready = False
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

    labels_source = True

    async def send(self, text, source: str = "direct"):
        self.write({"type": "proactive", "text": text, "source": source, "mirror": False})
        await self.flush()

    async def recovered(self, text: str):
        """重启前发的这句现在接着处理：客户端显示成一条用户消息，后面的回复才接得上。"""
        self.write({"type": "recovered", "text": text})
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
                    "fallback": text_fallback, "buttons": [b["label"] for b in buttons],
                    "primary": next((i for i, b in enumerate(buttons) if b["primary"]), None),      # 哪个是主按钮；没有就都一样
                    **({"local": card["local"]} if card.get("local") else {})})                      # 只给桌面端的扩展脚本看，见 cards.py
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
            return "gone"
        fut = asyncio.get_running_loop().create_future()
        self.pending[req.id] = fut
        self.write({"type": "approval_request", "id": req.id, "tool": req.tool, "summary": req.summary,
                    "allow_task_grant": req.allow_task_grant, "labels": req.labels, **({"aside": True} if req.aside else {})})
        await self.flush()
        try:
            return await fut
        finally:
            self.pending.pop(req.id, None)
            if fut.cancelled():              # 等够时间了，或者用户中断了这一轮
                self.write({"type": "approval_closed", "id": req.id})

    def answer(self, approval_id: str, choice: str) -> bool:
        fut = self.pending.get(approval_id)
        if fut is None or fut.done():
            return False
        fut.set_result(choice if choice in ("once", "task") else "deny")
        return True

    def close(self):
        self.closed = True
        for fut in self.pending.values():   # 断线：没有人能在这里点了
            if not fut.done():
                fut.set_result("gone")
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
        await _persist(lambda: tmp.replace(path))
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
                await _persist(path.unlink)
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

    one_click_cards = True    # 一张卡只能点一次：按钮之间各管各的那种卡片（晚间的疑问、预测对账）不往这里发
    labels_source = True      # send 可以带来源：客户端据此写“判断”还是“提醒”

    async def reachable(self) -> bool:
        return any(c.client == "tui" for c in self._live())

    def window(self) -> str | None:
        """现在开着的窗口（最近连上的那个），画好了的才算；没有就是 None。"""
        return next((c.name for c in reversed(self._live()) if c.client == "tui" and c.ready), None)

    async def send(self, text, source: str = "direct", *, missed: str = ""):
        """网关把 local 当作主动消息的投递渠道（没有手机入口）时走这里；missed：本来该发到那个渠道，没发出去。"""
        if not await self.reachable():
            raise RuntimeError("没有在线的 CLI 客户端")
        await self._broadcast({"type": "proactive", "text": text, "source": source, "mirror": False,
                               **({"missed": missed} if missed else {})})

    async def reply(self, text):   # 不会被当作 origin 用；保留接口完整
        await self.send(text)

    async def mirror(self, text: str, source: str, *, via: str):
        """主动消息已经发到手机：CLI 在线时同步显示一份（D55 ⑤），不占配额、不报错。"""
        await self._broadcast({"type": "proactive", "text": text, "source": source, "mirror": True, "via": via})

    async def relay(self, role: str, text: str, via: str):
        """D71 ⑤：手机上的一轮对话转给本机交互客户端：桌面端的气泡带渠道标签，
        TUI 只显示一行提示（D55 ⑤ 的行为不变）。不转流式片段，只转用户原话和最终回复。"""
        await self._broadcast({"type": "relay", "role": role, "text": text, "via": via})

    async def catalog(self, info: dict):
        """开关扩展之后：命令补全、桌面端的侧栏和页面跟着变，不用重连。"""
        await self._broadcast({"type": "catalog", **info})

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
            writer.write(_dump({"type": "error", "text": "coding sub-agent 正在运行，暂不接受新连接（审批请在手机或原来的窗口里处理）"}))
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
        conn.write({"type": "welcome", "name": name, "proto": PROTO, "features": FEATURES,
                    "status": gw.status_snapshot(), **gw.catalog()})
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

    async def _reply(self, conn: LocalConn, msg: dict):
        conn.write(await self.gateway.request(msg))
        await conn.flush()

    async def _card_done(self, conn: LocalConn, cid: str, res):
        """按钮要做的事得一会儿（比如把改动合进项目）：做完再说结果。"""
        try:
            text = describe(await res)
        except Exception as e:                  # 网关记过日志了
            text = f"处理失败：{e}"
        conn.write({"type": "card_result", "card": cid, "text": text})
        await conn.flush()

    async def _dispatch(self, conn: LocalConn, msg: dict):
        gw = self.gateway
        kind = msg.get("type")
        if kind == "input":
            text = str(msg.get("text") or "").strip()
            if not text:
                return
            if not text.startswith("/") and gw.busy() and gw.origin != conn.name:
                where = "另一个窗口里" if gw.origin.startswith("local") else f"{names.table().get(gw.origin, gw.origin)}上"
                conn.write({"type": "error", "text": f"{where}有任务在运行，等它结束再发（斜杠命令不受影响）"})
                await conn.flush()
                return
            mode = msg.get("if_busy")
            ref = str(msg.get("id") or "")[:40]
            gw.submit(Inbound(conn.name, text, if_busy=mode if mode in ("queue", "interrupt") else "steer", ref=ref))
            if ref:
                conn.write({"type": "received", "id": ref})
                await conn.flush()
        elif kind == "ready":
            conn.ready = True
            conn.spawn(gw.recovery.on_ready(conn))
        elif kind == "approval":
            aid, choice = str(msg.get("id") or ""), str(msg.get("choice") or "deny")
            if not conn.answer(aid, choice) and aid.startswith("p"):       # 刚好到时间、还没收起来的那一下点的
                await conn.send(describe(gw.on_card_action({"kind": "approval", "approval_id": aid, "choice": choice}, conn.name)))
        elif kind == "card_action":
            cid = str(msg.get("card") or "")
            value = conn.card_action(cid, msg.get("index"))
            if value is None:
                text = "这张卡片已经处理过了（或者网关重启过）。可以改用卡片里提示的 confirm / discard 命令。"
            else:
                try:
                    res = gw.on_card_action(value, conn.name)
                    if inspect.isawaitable(res):        # 要做一会儿的：做完再说，不挡这条连接后面的消息
                        conn.spawn(self._card_done(conn, cid, res))
                        return
                    text = describe(res)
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
        elif gw.page(kind):                   # 各个页面，底座的和扩展的都走这里（D83）
            if gw.slow(kind):      # 要联网或读大文件：另起任务，不挡这条连接后面的消息（比如用户正要发话）
                conn.spawn(self._reply(conn, msg))
            else:
                await self._reply(conn, msg)
        elif msg.get("req") is not None:      # 等着回复的请求不能默默丢掉：页面会一直等到超时（12-23，页面比网关新）
            conn.write({"type": "error", "req": msg["req"], "text": f"正在运行的网关不认识这个请求（{kind}），多半是更新后还没重启，重启网关再试"})
            await conn.flush()


async def _safe_drain(writer):
    try:
        await writer.drain()
    except (ConnectionError, RuntimeError):
        pass
