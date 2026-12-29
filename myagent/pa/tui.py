"""pa 的 TUI（D55 ④ / D59 / D60）：仿 Pi——输入框固定在最下面，对话区在它上方单独滚动。

全屏布局（像 vim 一样占用整个终端窗口，退出后终端恢复原样）：

    对话区：表头 → 已定稿的消息块（用户消息 / 助手正文 / 工具块 / 主动消息）→ Live 区
            （流式正文、运行中的工具、思考过程、等待提示、待答的审批）；鼠标滚轮 / PageUp / PageDown 翻看
    ──────────────────────────────  上边框
    学习 › 输入框（多行；Enter 发送，Ctrl+J / Esc Enter 换行）
    ──────────────────────────────  下边框
    召回开 · 飞书在线 · 下一个 …                127.0.0.1:端口
    运行中 12s · Esc 中断                          （只在运行 / 审批 / 翻看历史时出现）

为什么是全屏（D60，12-09 两轮实机反馈）：
- D55 的做法是“运行时锁住输入、结束后再弹出 prompt”，输入时屏幕上只剩输入那一行，看不着回复打字；
- 第一版改成非全屏常驻 prompt，回复打印进终端自己的滚动历史——但鼠标滚轮滚的是整个终端，输入框也跟着跑，
  VS Code 终端里“清屏并把输入框垫到底部”也不生效。全屏后对话区自己管滚动，输入框和状态栏永远在最下面。
  代价：终端自己的选择被鼠标捕获占用。很多终端按住 Shift 可以绕过捕获，但 Windows 上 prompt_toolkit 走 Win32 控制台
  输入，VS Code 终端把 Shift+拖动也转发给程序，而转换时又丢了 Shift 状态，结果两边都不选（12-11 用户实测）。
  所以 D64 在对话区里自己实现 Shift+拖选：按住 Shift 拖动时反色显示选区，松开鼠标就写进系统剪贴板（Pi 是松开即复制，
  这里加了 Shift 门槛，平时的点击和滚轮照常翻页）。Shift 状态优先取鼠标事件里的修饰键，Windows 上取不到就直接读键盘状态。

交互：
- 运行中也能输入：斜杠命令立即执行；普通消息按 Enter 后二选一（D82）：打断当前任务，或排到下一轮。默认选中排队，
  多按一次 Enter 不会误停任务；Esc 把这条放回输入框。以前是不问就插进正在跑的那一轮，用户分不清它到底有没有打断任务。
  还没选任务就跑完了：两种选法结果一样，直接发出去。排队的几条列在对话区底部，轮到时才作为用户消息出现；
- Esc 中断自己发起的 run；有待答审批时 y / t / n 直接作答（Esc 也算拒绝）。中断时还排着队的消息会退回输入框；
- 确认卡片（D64，Playbook / Spot / 行程预览等）贴在对话流里、跟在回复后面，输入框空着时按数字键选按钮，Esc 收起，
  /card 重新打开。原来是居中弹窗，会压住正在看的内容（12-22 用户实测），已取消；
  按钮的具体值留在网关，客户端只回传“卡片编号 + 第几个按钮”；
- 下载、git clone 这类命令运行时，工具块里有实时进度条（网关的 tool_progress）；
- 按住 Shift 用鼠标拖选对话区文字，松开即复制；/copy 复制上一条回复，/copy all 复制整段对话；
- Ctrl+C：有输入先清空，在运行就中断，空闲时连按两次退出；Ctrl+D 空输入时退出。

渲染状态都在 View 里（纯数据 + rich 渲染，不碰终端），对话区的排版和滚动在 Tui.chat_lines / ChatControl，测试直接驱动它们。
"""
import asyncio
import io
import os
import shutil
import sys
import textwrap
import time

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import ANSI, FormattedText, to_formatted_text
from prompt_toolkit.formatted_text.utils import split_lines
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import FloatContainer, Float, HSplit, Layout, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl, UIContent, UIControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType, MouseModifier
from prompt_toolkit.utils import get_cwidth
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.styles import Style
from rich.cells import cell_len
from rich.console import Console, Group
from rich.text import Text

from .client import GatewayOffline, GatewayRejected, connect
from .clipboard import ClipboardError, copy_text
from .theme import (approval_panel, assistant_block, card_panel, choice_panel, load_theme, proactive_panel, tool_block,
                    user_block)

LOCAL_COMMANDS = [{"cmd": "/exit", "desc": "退出 pa（网关继续在后台运行）"},
                  {"cmd": "/clear", "desc": "清屏"},
                  {"cmd": "/copy", "desc": "复制上一条回复到剪贴板（/copy all 复制整段对话，/copy 2 复制倒数第 2 条）"},
                  {"cmd": "/card", "desc": "重新打开收起的确认卡片"}]


def approval_words(req: dict) -> dict:
    """审批的三个选项叫什么：网关给了就用网关的。"""
    return {"once": "允许一次", "task": "本任务内总是允许", "deny": "拒绝", **(req.get("labels") or {})}


TEXTS_LIMIT = 400
BUSY_CHOICES = (("interrupt", "打断当前任务，马上处理这条"), ("queue", "排到下一轮，等当前任务结束再处理"))
QUEUE = 1                 # 默认选中的一项：排队不会丢掉正在做的事


class SlashCompleter(Completer):
    def __init__(self, commands: list[dict]):
        self.commands = commands + LOCAL_COMMANDS

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if not text.startswith("/") or "\n" in text:
            return
        if " " not in text:
            for c in self.commands:
                if c["cmd"].startswith(text):
                    yield Completion(c["cmd"], start_position=-len(text), display_meta=c["desc"])


def render_ansi(renderables, width: int, color_system: str | None = "truecolor") -> str:
    """rich 渲染成带 ANSI 转义的字符串：Live 区交给 prompt_toolkit 的 ANSI()，定稿块交给 print_formatted_text。"""
    con = Console(file=io.StringIO(), width=max(20, width), force_terminal=color_system is not None,
                  color_system=color_system, legacy_windows=False, highlight=False)
    for r in renderables:
        con.print(r)
    return con.file.getvalue()


class View:
    """一个连接上的全部渲染状态。handle(msg) 返回要定稿打印的块；Live 区的内容由 live() 给出。"""

    def __init__(self, theme: dict, clock=time.monotonic):
        self.theme, self.clock = theme, clock
        self.names: dict[str, str] = {}     # 消息来源等内部名字的中文叫法，网关给
        self.buf: list[str] = []            # 正在流式输出的正文
        self.thinking: list[str] = []
        self.pending: list[dict] = []       # 运行中的工具
        self.asks: list[dict] = []          # 待答的审批请求，先答最前面那个。后台的活也会问，所以可能不止一个
        self.card: dict | None = None       # 等用户选的确认卡片 {id, title, text, buttons}
        self.card_hidden: dict | None = None   # Esc 收起、还没处理的卡片（/card 重新打开）
        self.texts: list[tuple[str, str]] = []   # (谁, 纯文本)：/copy 用，rich 块里取不回原文
        self.running = False                # 自己发起的输入还没收到回复
        self.turn = False                   # 其中有一轮对话在跑（不只是斜杠命令）：这时再发消息要先选打断还是排队
        self.choice: dict | None = None     # 等用户选的那条消息 {text, sel}
        self.queued: list[str] = []         # 网关里排队的消息（以网关告诉的为准）
        self.unshown: dict[str, str] = {}   # 发出去、但还没显示成用户消息的：编号 → 原文，轮到时再显示
        self.unsaved: dict[str, str] = {}   # 发出去、网关还没说存下来的：编号 → 原文，断开时放回输入框
        self.started: float | None = None   # 这次运行从什么时候开始（状态栏显示秒数）
        self.waiting_since: float | None = None   # 发出后还没收到任何事件
        self.streamed = False
        self.status: dict = {}
        self.closed = False

    # ---------- 发出输入 ----------
    def on_sent(self, turn: bool = True):
        now = self.clock()
        self.turn = self.turn or turn
        if not self.running:
            self.started = now
        self.running = True
        self.waiting_since = self.waiting_since or now

    # ---------- 收到消息 ----------
    def _commit(self) -> list:
        if not self.buf:
            return []
        text = "".join(self.buf)
        self.buf.clear()
        return [assistant_block(text)]

    def _finish_tool(self, name: str, result, is_error: bool):
        idx = next((i for i, p in enumerate(self.pending) if p["name"] == name), 0 if self.pending else None)
        args = self.pending.pop(idx)["args"] if idx is not None else {}
        return tool_block(name, args, self.theme, state="error" if is_error else "success", result=result)

    def _flush_pending(self, reason: str) -> list:
        out = []
        while self.pending:
            out.append(self._finish_tool(self.pending[0]["name"], reason, True))
        return out

    def _done(self):
        self.running, self.started, self.waiting_since, self.streamed = False, None, None, False
        self.turn = False
        self.thinking.clear()

    def remember(self, who: str, text: str):
        if text:
            self.texts.append((who, text))
            del self.texts[:-TEXTS_LIMIT]

    @property
    def approval(self) -> dict | None:
        return self.asks[0] if self.asks else None

    def where(self, channel) -> str:
        """别的渠道叫什么：飞书……"""
        return self.names.get(channel, channel or "手机")

    def handle(self, msg: dict) -> list:
        th = self.theme
        t = msg.get("type")
        if t in ("delta", "tool_start", "tool_progress", "tool_end", "interim", "approval_request", "compaction") and not msg.get("aside"):
            self.waiting_since = None
            self.turn = True
            if not self.running:        # 比如排队的后续消息开始跑了
                self.running, self.started = True, self.clock()
        if t == "queued":
            self.queued = [str(x) for x in msg.get("texts") or []]
            return []
        if t == "received":             # 网关存下来了，断开也不会丢（D97）
            self.unsaved.pop(msg.get("id"), None)
            return []
        if t == "recovered":            # 重启前发的这句，现在接着处理
            text = msg.get("text") or ""
            self.on_sent(turn=not text.startswith("/"))
            self.remember("我", text)
            return [user_block(text, th)]
        if t == "approval_closed":
            self.asks = [a for a in self.asks if a.get("id") != msg.get("id")]
            return []
        if t == "turn_started":
            text = self.unshown.pop(msg.get("id"), None)
            self.on_sent()
            if text is None:            # 发的时候已经显示过了
                return []
            self.remember("我", text)
            return [user_block(text, th)]
        if t == "input_returned":
            back = msg.get("texts") or []       # 退回输入框的不会再“轮到它”
            self.unshown = {k: v for k, v in self.unshown.items() if v not in back}
            return []
        if t == "status":
            self.status = {k: v for k, v in msg.items() if k != "type"}
            return []
        if t == "delta":
            self.streamed = True
            (self.thinking if msg.get("kind") == "thinking" else self.buf).append(msg.get("text", ""))
            return []
        if t == "tool_start":
            out = self._commit()
            self.thinking.clear()
            self.pending.append({"name": msg.get("name") or "?", "args": msg.get("args") or {}})
            return out
        if t == "tool_progress":
            p = next((p for p in reversed(self.pending) if p["name"] == msg.get("name")), None)
            if p is not None:
                p["progress"] = (msg.get("text") or "", msg.get("percent"))
            return []
        if t == "tool_end":
            return [self._finish_tool(msg.get("name") or "?", msg.get("result"), bool(msg.get("is_error")))]
        if t == "compaction":
            return [Text(f"[上下文约 {msg.get('tokens_before')} tokens，正在压缩…]", style=th["muted"])]
        if t == "interim":
            self.remember("PA", msg.get("text") or "")
            return self._commit() + [assistant_block(msg.get("text") or "")]
        if t == "card":
            card = {"id": msg.get("id"), "title": msg.get("title") or "", "text": msg.get("text") or "",
                    "buttons": [str(b) for b in msg.get("buttons") or []]}
            self.remember("卡片", f"{card['title']}\n\n{card['text']}".strip())
            if card["buttons"] and card["id"]:
                self.card, self.card_hidden = card, None
            return self._commit() + [card_panel(card["title"], card["text"], card["buttons"], th)]
        if t == "card_result":
            for attr in ("card", "card_hidden"):
                c = getattr(self, attr)
                if c and c["id"] == msg.get("card"):
                    setattr(self, attr, None)
            return [Text(f"· {msg.get('text')}", style=th["muted"])]
        if t == "approval_request":
            self.asks.append(msg)
            return [] if msg.get("aside") else self._commit()
        if t == "proactive":
            source = msg.get("source")
            title = self.names.get(source, "提醒" if source else "主动消息")
            tag = (f"（{self.where(msg.get('via'))}已发，这里是副本）" if msg.get("mirror")
                   else f"（{self.where(msg['missed'])}没发出去，先在这里提醒你）" if msg.get("missed") else "")
            self.remember(title, msg.get("text") or "")
            return [proactive_panel(msg.get("text") or "", f"{title}{tag}", th)]
        if t == "relay":       # D71：手机上的对话。TUI 和以前一样只提示开始了一轮，不镜像内容
            if msg.get("role") != "user":
                return []
            return [Text(f"· {self.where(msg.get('via'))}上开始了一轮对话：{str(msg.get('text') or '')[:40]}", style=th["muted"])]
        if t == "error":
            out = self._commit() + self._flush_pending("（没有结果：出错了）")
            out.append(Text(msg.get("text") or "出错了", style=th["error"]))
            self.asks = [a for a in self.asks if a.get("aside")]
            self._done()
            return out
        if t in ("_closed", "bye"):
            out = self._commit() + self._flush_pending("（没有结果：网关断开）")
            out.append(Text("网关停了。orbit start 之后再运行 orbit。" if t == "bye" else "网关断开了，正在等它自己起来…", style=th["error"]))
            self.closed = True
            self.asks = []
            self._done()
            return out
        if t == "reply":
            reply = msg.get("text") or ""
            if msg.get("running"):      # 任务跑着时发的斜杠命令回话了：任务没结束，流式正文、工具、审批都别动
                self.waiting_since = None
                self.remember("PA", reply)
                return [assistant_block(reply)] if reply else []
            out = self._flush_pending("（没有结果：已停止）" if reply.startswith("[已停止]") else "（没有结果）")
            last = "".join(self.buf)
            streamed = self.streamed
            out = self._commit_reply(reply, last, streamed, out)
            if not reply.startswith("["):
                self.remember("PA", reply)
            self.asks = [a for a in self.asks if a.get("aside")]
            self._done()
            return out
        return []

    def _commit_reply(self, reply: str, last: str, streamed: bool, out: list) -> list:
        """回复定稿：流式出来的正文先落，再补流式里没有的部分（比如 skill 失败的附注）。"""
        th = self.theme
        blocks = self._commit() + out
        if streamed:
            if reply.startswith("["):                                  # [已停止] / [出错了]
                blocks.append(Text(reply, style=th["warning"]))
            elif last and reply.startswith(last):
                if len(reply) > len(last):
                    blocks.append(assistant_block(reply[len(last):]))
            elif reply:                                                # 最后的正文没有流式出来
                blocks.append(assistant_block(reply))
        elif reply:
            blocks.append(Text(reply, style=th["warning"]) if reply.startswith("[") else assistant_block(reply))
        return blocks

    # ---------- Live 区 ----------
    def waiting_line(self) -> str:
        if self.waiting_since is None:
            return ""
        sec = int(self.clock() - self.waiting_since)
        if sec < 1:
            return ""
        return f"⏳ 等待网关…（{sec}s）网关可能在补发早报或处理别的命令，可以继续输入"

    def live(self) -> list:
        th = self.theme
        parts = []
        wait = self.waiting_line()
        if wait:
            parts.append(Text(wait, style=th["warning"]))
        text = "".join(self.buf)
        if self.thinking and not text:
            parts.append(Text("💭 " + "".join(self.thinking)[-200:].replace("\n", " "), style=f"italic {th['thinking']}"))
        for p in self.pending:
            parts += [Text(""), tool_block(p["name"], p["args"], th, state="pending", progress=p.get("progress"))]
        if text:
            parts += [Text(""), assistant_block(text)]
        if self.approval:
            say = approval_words(self.approval)
            grant = f" · [t] {say['task']}" if self.approval.get("allow_task_grant") else ""
            summary = self.approval.get("summary") or self.approval.get("tool") or ""
            parts += [Text(""), approval_panel(f"{summary}\n\n[y] {say['once']}{grant} · [n] {say['deny']}（Esc 也是拒绝）", th)]
        if self.queued:
            parts.append(Text(""))
            parts += [Text(f"· 排到下一轮：{' '.join(t.split())[:80]}", style=th["muted"]) for t in self.queued]
        if self.choice:
            parts += [Text(""), choice_panel(self.choice["text"], [label for _, label in BUSY_CHOICES], self.choice["sel"], th)]
        return parts

    def card_keys(self) -> str:
        n = len(self.card["buttons"]) if self.card else 0
        return f"输入框空着时按 1{'-' + str(n) if n > 1 else ''} 选择 · Esc 收起（之后输入 /card 重新打开）"

    def footer_hint(self) -> str:
        if self.choice:
            return "按 1 打断 · 2 排队（Enter = 选中的那项，↑↓ 切换）· Esc 放回输入框"
        if self.approval:
            say = approval_words(self.approval)
            return f"等待审批：y {say['once']} · n {say['deny']}" + (f" · t {say['task']}" if self.approval.get("allow_task_grant") else "")
        if self.running:
            sec = int(self.clock() - (self.started or self.clock()))
            return f"运行中 {sec}s · Esc 中断 · 可以继续输入" + ("（发送时选打断还是排队）" if self.turn else "")
        if self.card:
            return "确认卡片：" + self.card_keys()
        return ""


class ChatControl(UIControl):
    """对话区：已定稿的块 + Live 区，按当前宽度渲染成行，只取可见的那一段。

    自己管滚动（鼠标滚轮 / PageUp / PageDown）：scroll = 离底部的行数，0 表示跟着最新内容走；
    往上翻着的时候来了新内容，scroll 跟着加，画面停在原处不跳。
    """

    def __init__(self, tui: "Tui"):
        self.tui = tui

    def is_focusable(self) -> bool:
        return False

    def create_content(self, width: int, height: int) -> UIContent:
        tui = self.tui
        lines = tui.chat_lines(width)
        total = len(lines)
        if tui.scroll and total > tui._last_total:
            tui.scroll += total - tui._last_total
        tui._last_total = total
        tui.chat_height = height
        tui.scroll = max(0, min(tui.scroll, total - height)) if total > height else 0
        start = total - height - tui.scroll if total > height else 0
        tui._view_start, tui._lines = start, lines
        visible = [tui.highlight(start + i, line) for i, line in enumerate(lines[start:start + height])]
        return UIContent(get_line=lambda i: visible[i], line_count=len(visible), show_cursor=False)

    def mouse_handler(self, mouse_event: MouseEvent):
        tui = self.tui
        kind = mouse_event.event_type
        if kind == MouseEventType.SCROLL_UP:
            tui.scroll_by(3)
            return None
        if kind == MouseEventType.SCROLL_DOWN:
            tui.scroll_by(-3)
            return None
        pos = (tui._view_start + mouse_event.position.y, mouse_event.position.x)   # 对话区里的绝对行号、列（按显示宽度）
        if kind == MouseEventType.MOUSE_DOWN and mouse_event.button == MouseButton.LEFT:
            if tui.shift_pressed(mouse_event):
                tui.start_selection(pos)
            else:
                tui.clear_selection()
            return None
        if not tui.selecting:
            return NotImplemented
        if kind == MouseEventType.MOUSE_MOVE and mouse_event.button == MouseButton.LEFT:
            tui.extend_selection(pos)
            return None
        if kind in (MouseEventType.MOUSE_UP, MouseEventType.MOUSE_MOVE):   # 松开（或在别处松开后又移回来）
            if kind == MouseEventType.MOUSE_UP:
                tui.extend_selection(pos)
            tui.finish_selection()
            return None
        return NotImplemented


def shift_pressed(mouse_event: MouseEvent) -> bool:
    """鼠标事件带了修饰键就用它；Windows 上 prompt_toolkit 的 Win32 路径不带修饰键，直接读键盘状态。"""
    if MouseModifier.SHIFT in (mouse_event.modifiers or ()):
        return True
    if sys.platform == "win32":
        import ctypes
        return bool(ctypes.windll.user32.GetAsyncKeyState(0x10) & 0x8000)   # VK_SHIFT，最高位 = 现在按着
    return False


def _cells(text: str):
    """逐字符给出 (字符, 起始列, 宽度)：中文占两列，选区按显示列算。"""
    col = 0
    for ch in text:
        w = get_cwidth(ch)
        yield ch, col, w
        col += w


def _cell_slice(text: str, c0: int, c1: int) -> str:
    return "".join(ch for ch, col, w in _cells(text) if col + max(w, 1) > c0 and col < c1)


def _to_lines(ansi: str) -> list:
    return list(split_lines(to_formatted_text(ANSI(ansi.rstrip("\n")))))


class Tui:
    HISTORY_LIMIT = 400        # 对话区最多保留多少个块（更早的在会话日志里，/trace replay 能看）
    INPUT_MAX_ROWS = 10

    def __init__(self, home, *, pt_input=None, pt_output=None):
        self.home = home
        self.pt_input, self.pt_output = pt_input, pt_output   # 演示 / 测试时用管道输入代替键盘
        self.theme = load_theme()
        self.view = View(self.theme)
        self.client = None
        self.app: Application | None = None
        self.buffer: Buffer | None = None
        self.port = None
        self.history: list[tuple[int, object]] = []           # (块编号, rich 可渲染对象)
        self._bid = 0
        self._cache: dict[int, list] = {}
        self._cache_width: int | None = None
        self.scroll = 0
        self._last_total = 0
        self.chat_height = 20
        self._ctrl_c_at = 0.0
        self.can_choose = True              # 网关支持“打断 / 排队”（连着更新前的网关时没有，退回以前的插话）
        self.keeps = True                   # 网关会把收下的话存着（同上）
        self.back_within = 90.0             # 断开后等多久：守护进程隔几秒拉起它一次，拉几次就停手
        self._seq = 0                       # 消息编号
        self.notice = ""                    # 状态栏里的一次性提示（比如“再按一次 Ctrl+C 退出”）
        self.emitted: list | None = None    # 测试时设成列表：定稿块另存一份，方便断言
        self.copier = copy_text             # 测试时换成假的，不碰真剪贴板
        self.shift_pressed = shift_pressed  # 测试时换成假的
        self.sel_anchor: tuple[int, int] | None = None   # Shift+拖选的起点 / 终点：(对话区绝对行号, 显示列)
        self.sel_end: tuple[int, int] | None = None
        self.selecting = False
        self._view_start = 0
        self._lines: list = []

    # ---------- 对话区内容 ----------
    async def emit(self, blocks: list):
        """定稿：块进对话区历史（不再打印到终端滚动历史，全屏模式下输入框才能一直固定在底部）。"""
        if not blocks:
            return
        if self.emitted is not None:
            self.emitted.extend(blocks)
        for b in blocks:
            self._bid += 1
            self.history.append((self._bid, b))
        if len(self.history) > self.HISTORY_LIMIT:
            drop = len(self.history) - self.HISTORY_LIMIT
            for bid, _ in self.history[:drop]:
                self._cache.pop(bid, None)
            self.history = self.history[drop:]
        self._invalidate()

    def chat_lines(self, width: int) -> list:
        width = max(20, width - 1)
        if width != self._cache_width:                         # 改了窗口宽度：按新宽度重新排版
            self._cache, self._cache_width = {}, width
            self.clear_selection()                             # 行号对不上了
        lines: list = []
        for bid, block in self.history:
            if bid not in self._cache:
                self._cache[bid] = _to_lines(render_ansi([Text(""), block], width))
            lines += self._cache[bid]
        live = self.view.live()
        if live:
            lines += _to_lines(render_ansi([Text("")] + live, width))
        return lines

    # ---------- Shift+拖选复制 ----------
    def _sel_range(self):
        if self.sel_anchor is None or self.sel_end is None:
            return None
        return tuple(sorted((self.sel_anchor, self.sel_end)))

    def _line_span(self, idx: int, rng) -> tuple[int, int] | None:
        (l0, c0), (l1, c1) = rng
        if not l0 <= idx <= l1:
            return None
        return (c0 if idx == l0 else 0, c1 + 1 if idx == l1 else 1 << 30)   # 终点那一格也算选中

    def highlight(self, idx: int, line: list) -> list:
        rng = self._sel_range()
        span = self._line_span(idx, rng) if rng else None
        if span is None:
            return line
        out = []
        for frag in line:
            style, text = frag[0], frag[1]
            for ch, col, w in _cells(text):
                hit = col + max(w, 1) > span[0] and col < span[1]
                out.append((f"{style} reverse" if hit else style, ch))
        return out

    def start_selection(self, pos: tuple[int, int]):
        self.sel_anchor = self.sel_end = pos
        self.selecting = True
        self._invalidate()

    def extend_selection(self, pos: tuple[int, int]):
        if self.selecting:
            self.sel_end = pos
            self._invalidate()

    def clear_selection(self):
        if self.sel_anchor is not None:
            self.sel_anchor = self.sel_end = None
            self.selecting = False
            self._invalidate()

    def selected_text(self) -> str:
        rng = self._sel_range()
        if rng is None:
            return ""
        out = []
        for idx in range(rng[0][0], min(rng[1][0], len(self._lines) - 1) + 1):
            text = "".join(frag[1] for frag in self._lines[idx])
            c0, c1 = self._line_span(idx, rng)
            out.append(_cell_slice(text, c0, c1).rstrip())    # rich 会用空格补满行宽，去掉
        if len(out) > 1:   # 第二行起是从行首选的：去掉消息块左边的留白，代码块内部的相对缩进保留
            out = out[:1] + textwrap.dedent("\n".join(out[1:])).split("\n")
        return "\n".join(out).strip("\n")

    def finish_selection(self) -> str:
        """松开鼠标：选中的文字写进剪贴板，选区保持反色直到下一次点击。返回状态栏提示。"""
        self.selecting = False
        text = self.selected_text()
        if not text.strip():
            self.clear_selection()
            return ""
        try:
            self.copier(text)
            self.notice = f"已复制 {len(text)} 个字符"
        except ClipboardError as e:
            self.notice = f"复制失败：{e}"
        self._invalidate()
        return self.notice

    def scroll_by(self, delta: int):
        self.scroll = max(0, self.scroll + delta)
        self._invalidate()

    def _invalidate(self):
        if self.app is not None and self.app.is_running:
            self.app.invalidate()

    # ---------- 输入框和状态栏 ----------
    def _size(self) -> tuple[int, int]:
        try:
            if self.app is not None and self.app.is_running:
                size = self.app.output.get_size()
                return size.columns, size.rows
        except Exception:
            pass
        size = shutil.get_terminal_size((100, 30))
        return size.columns, size.lines

    def _prefix(self) -> str:
        return "› "

    def _line_prefix(self, lineno: int, wrap_count: int):
        if lineno == 0 and wrap_count == 0:
            return [(f"bold fg:{self.theme['accent']}", self._prefix())]
        return [("", " " * cell_len(self._prefix()))]

    def _input_height(self) -> Dimension:
        width = max(10, self._size()[0] - cell_len(self._prefix()) - 1)
        text = self.buffer.text if self.buffer is not None else ""
        rows = sum(max(1, -(-cell_len(line) // width)) for line in text.split("\n"))
        rows = min(rows, self.INPUT_MAX_ROWS)
        return Dimension(min=rows, max=rows)

    def footer(self):
        """状态栏：左边召回、手机入口、下一个任务，右边网关地址；运行 / 审批 / 翻看历史时多一行提示。"""
        width, _ = self._size()
        s = self.view.status
        if self.view.closed:
            left = "网关已断开 · orbit start 后重新进入（Ctrl+D 退出）"
        else:
            nxt = s.get("next_job") or {}
            parts = [f"召回{'开' if s.get('recall') else '关'}"]
            if s.get("remote"):
                parts.append(f"{self.view.where(s['remote'])}在线")
            if nxt:
                parts.append(f"下一个：{nxt.get('name')} {nxt.get('at')}")
            if s.get("busy") and s.get("busy_origin") and not str(s.get("busy_origin")).startswith("local"):
                parts.append(f"{self.view.where(s['busy_origin'])}上有任务在跑")
            left = " · ".join(parts)
        right = f"127.0.0.1:{self.port}" if self.port else ""
        pad = max(1, width - 1 - cell_len(left) - cell_len(right))
        out = [("class:footer", left + " " * pad + right)]
        hint = self._hint()
        if hint:
            out.append(("class:footer.hint", "\n" + hint))
        return FormattedText(out)

    def _hint(self) -> str:
        hints = [h for h in (self.notice or self.view.footer_hint(),
                             "↑ 正在看更早的内容 · PageDown / 滚轮回到底部" if self.scroll else "") if h]
        return " · ".join(hints)

    def _footer_height(self) -> Dimension:
        rows = 2 if self._hint() else 1
        return Dimension(min=rows, max=rows)

    # ---------- 交互 ----------
    async def submit(self, text: str) -> bool:
        """返回 False 表示要退出。"""
        text = text.strip()
        if not text:
            return True
        if text in ("/exit", "/quit"):
            return False
        if text == "/copy" or text.startswith("/copy "):
            self.copy(text.partition(" ")[2].strip())
            self._invalidate()
            return True
        if text == "/card":
            if self.view.card_hidden:
                self.view.card, self.view.card_hidden = self.view.card_hidden, None
                card = self.view.card       # 原来那张可能早翻上去了：在底部再贴一份
                await self.emit([card_panel(card["title"], card["text"], card["buttons"], self.theme)])
                self.scroll = 0
            elif not self.view.card:
                self.notice = "没有待处理的确认卡片"
            self._invalidate()
            return True
        if text == "/clear":
            self.clear_selection()
            self.history.clear()
            self._cache.clear()
            self.scroll = 0
            self._invalidate()
            return True
        if self.view.closed:
            self.notice = "网关已断开，发不出去：orbit start 之后重新打开 orbit"
            return True
        self.scroll = 0                     # 发消息就回到底部
        if self.can_choose and self.view.turn and not text.startswith("/"):
            if self.view.choice is not None:             # 还没选又写了一条：并到一起选
                self.view.choice["text"] += f"\n{text}"
            else:
                self.view.choice = {"text": text, "sel": QUEUE}
            self._invalidate()
            return True
        await self._send_input(text)
        return True

    async def _send_input(self, text: str, mode: str = "queue", *, show: bool = True):
        """show=False：现在还轮不到它，先不显示成用户消息，等网关说开始处理了再显示，对话区的先后才和实际一致。
        默认也带 queue：万一这一刻网关其实在忙（TUI 还没收到事件），宁可排队也不要悄悄插话。"""
        msg = {"type": "input", "text": text}
        if self.can_choose:
            self._seq += 1
            msg |= {"if_busy": mode, "id": f"m{self._seq}"}
            self.view.unsaved[msg["id"]] = text
        if show:
            await self.emit([user_block(text, self.theme)])
            self.view.remember("我", text)
        else:
            self.view.unshown[msg["id"]] = text
        await self.client.send(msg)
        if show:
            self.view.on_sent(turn=not text.startswith("/"))

    async def choose_busy(self, index: int | None = None):
        """任务运行中发的那条：0 打断当前任务，1 排到下一轮；不给就用选中的那项。"""
        c, self.view.choice = self.view.choice, None
        if c is None:
            return
        await self._send_input(c["text"], BUSY_CHOICES[c["sel"] if index is None else index][0], show=False)
        self._invalidate()

    def move_choice(self):
        if self.view.choice:
            self.view.choice["sel"] = 1 - self.view.choice["sel"]
            self._invalidate()

    def cancel_choice(self, notice: str = "已放回输入框，任务继续运行"):
        c, self.view.choice = self.view.choice, None
        if c:
            self.restore_input([c["text"]], notice)

    async def settle_choice(self, msg: dict):
        """还没选，这一轮就结束了。正常跑完：两种选法结果一样，直接发。被停下或断线：用户可能改主意了，放回输入框。"""
        if self.view.closed:                # 网关存下来的，它起来后会接着处理（D97）；没存下来的、还没选的放回输入框
            v = self.view
            kept, texts = len(v.queued) if self.keeps else 0, list(v.unsaved.values()) if self.keeps else v.queued
            texts += [v.choice["text"]] if v.choice else []
            v.queued, v.choice = [], None
            v.unsaved.clear()
            v.unshown.clear()
            self.restore_input(texts, "网关断开了，没送到的消息放回输入框了")
            if kept:
                self.notice = f"网关断开了：排队的 {kept} 条它都存着，起来后接着处理" + ("；没送到的放回输入框了" if texts else "")
            return
        if self.view.choice is None or self.view.turn:
            return
        if msg.get("type") != "reply" or str(msg.get("text") or "").startswith("[已停止]"):
            self.cancel_choice("任务停下了，刚才那条放回输入框了，按 Enter 发送")
            return
        c, self.view.choice = self.view.choice, None
        await self._send_input(c["text"], show=not self.view.queued)     # 前面还有排队的：照样等轮到再显示
        self.notice = "任务刚好结束，这条直接发出去了"

    def copy(self, arg: str = "") -> str:
        """/copy：上一条回复；/copy N：倒数第 N 条回复；/copy all：整段对话（含自己的输入）。返回提示文字。"""
        texts = self.view.texts
        if arg == "all":
            content = "\n\n".join(f"{who}：{t}" for who, t in texts)
        else:
            replies = [t for who, t in texts if who in ("PA", "卡片")]
            n = int(arg) if arg.isdigit() and int(arg) > 0 else 1
            content = replies[-n] if len(replies) >= n else ""
        if not content:
            self.notice = "还没有可以复制的回复"
            return self.notice
        try:
            self.copier(content)
            self.notice = f"已复制 {len(content)} 个字符到剪贴板"
        except ClipboardError as e:
            self.notice = f"复制失败（{e}）：可以按住 Shift 用鼠标拖选复制"
        return self.notice

    async def choose_card(self, index: int):
        card = self.view.card
        if card is None or not 0 <= index < len(card["buttons"]):
            return
        self.view.card = None
        await self.client.send({"type": "card_action", "card": card["id"], "index": index})
        await self.emit([Text(f"· 你选择了「{card['buttons'][index]}」：{card['title']}", style=self.theme["muted"])])

    def hide_card(self):
        if self.view.card is not None:
            self.view.card_hidden, self.view.card = self.view.card, None
            self.notice = "卡片已收起：输入 /card 重新打开，或用卡片里提示的 confirm / discard 命令"
            self._invalidate()

    async def answer(self, key: str):
        req = self.view.approval
        if req is None:
            return
        choice = {"y": "once", "t": "task"}.get(key, "deny")
        if choice == "task" and not req.get("allow_task_grant"):
            return
        self.view.asks.pop(0)
        await self.client.send({"type": "approval", "id": req["id"], "choice": choice})
        label = {"once": "已允许一次", "task": "本任务内总是允许", "deny": "已拒绝", **(req.get("labels") or {})}[choice]
        await self.emit([Text(f"· {label}：{req.get('tool') or req.get('summary') or ''}", style=self.theme["muted"])])

    async def stop(self):
        if self.view.running:
            await self.client.send({"type": "stop"})
            self.notice = "已发送中断（只能中断自己发起的任务；排队中的命令停不了）"
            self._invalidate()

    def restore_input(self, texts: list[str], notice: str = "已中断：刚才还没处理的消息放回输入框了，改完按 Enter 重发"):
        """中断时排着队、没得到回应的消息放回输入框；正在打的草稿接在后面，不覆盖。"""
        back = "\n".join(t for t in texts if t)
        if not back or self.buffer is None:
            return
        draft = self.buffer.text
        self.buffer.text = f"{back}\n{draft}" if draft else back
        self.buffer.cursor_position = len(self.buffer.text)
        self.notice = notice
        self._invalidate()

    def on_ctrl_c(self, buffer) -> str:
        """返回动作：clear / back / stop / arm / exit（测试用）。"""
        if buffer.text:
            buffer.reset()
            return "clear"
        if self.view.choice:
            self.cancel_choice()
            return "back"
        if self.view.running:
            asyncio.ensure_future(self.stop())
            return "stop"
        now = time.monotonic()
        if now - self._ctrl_c_at < 2:
            return "exit"
        self._ctrl_c_at = now
        self.notice = "再按一次 Ctrl+C 退出（网关继续在后台运行）"
        return "arm"

    def _accept(self, buff: Buffer) -> bool:
        text = buff.text
        self.notice = ""

        async def go():
            if not await self.submit(text) and self.app is not None:
                self.app.exit()
        asyncio.ensure_future(go())
        return False                         # False：清空输入框（文本已记进历史）

    def _bindings(self) -> KeyBindings:
        kb = KeyBindings()
        approval = Condition(lambda: self.view.approval is not None)
        # 卡片贴在对话流里，不占焦点：输入框里有字时数字键就是打字；还在运行时 Esc 先管中断
        choice_open = Condition(lambda: self.view.choice is not None)
        choice_pick = choice_open & Condition(lambda: self.buffer is None or not self.buffer.text)   # 又在打字了，按键就归输入框
        card_open = Condition(lambda: self.view.card is not None and self.view.approval is None and self.view.choice is None)
        card_pick = card_open & Condition(lambda: self.buffer is None or not self.buffer.text)
        card_esc = card_open & Condition(lambda: not self.view.running)

        @kb.add("enter")
        def _(event):
            buf = event.current_buffer
            if buf.complete_state and buf.complete_state.current_completion:
                buf.apply_completion(buf.complete_state.current_completion)
                return
            buf.validate_and_handle()

        for i, key in enumerate(("1", "2")):
            @kb.add(key, filter=choice_pick, eager=True)
            def _(event, i=i):
                asyncio.ensure_future(self.choose_busy(i))

        @kb.add("enter", filter=choice_pick, eager=True)
        def _(event):
            asyncio.ensure_future(self.choose_busy())

        @kb.add("up", filter=choice_pick, eager=True)
        @kb.add("down", filter=choice_pick, eager=True)
        def _(event):
            self.move_choice()

        @kb.add("escape", filter=choice_open, eager=True)
        def _(event):
            self.cancel_choice()

        @kb.add("escape", "enter")
        @kb.add("c-j")
        def _(event):
            event.current_buffer.insert_text("\n")

        for key in ("y", "t", "n"):
            @kb.add(key, filter=approval, eager=True)
            def _(event, key=key):
                asyncio.ensure_future(self.answer(key))

        @kb.add("escape", filter=approval & ~choice_open, eager=True)
        def _(event):
            asyncio.ensure_future(self.answer("n"))

        for digit in "123456789":
            @kb.add(digit, filter=card_pick, eager=True)
            def _(event, digit=digit):
                asyncio.ensure_future(self.choose_card(int(digit) - 1))

        @kb.add("escape", filter=card_esc, eager=True)
        def _(event):
            self.hide_card()

        @kb.add("escape", filter=~approval & ~card_esc & ~choice_open)
        def _(event):
            asyncio.ensure_future(self.stop())

        @kb.add("c-c")
        def _(event):
            if self.on_ctrl_c(event.current_buffer) == "exit":
                event.app.exit()

        @kb.add("c-d")
        def _(event):
            if not event.current_buffer.text:
                event.app.exit()

        @kb.add("pageup")
        def _(event):
            self.scroll_by(max(3, self.chat_height - 2))

        @kb.add("pagedown")
        def _(event):
            self.scroll_by(-max(3, self.chat_height - 2))

        return kb

    def build(self, commands: list[dict]) -> Application:
        """全屏布局：对话区（自己滚动）→ 上边框 → 输入框 → 下边框 → 状态栏。补全菜单浮在光标旁边。"""
        accent = self.theme["accent"]
        self.buffer = Buffer(
            multiline=True, completer=SlashCompleter(commands), complete_while_typing=True,
            history=FileHistory(str(self.home / "pa_history")), accept_handler=self._accept,
        )
        input_window = Window(BufferControl(self.buffer), height=self._input_height, wrap_lines=True,
                              get_line_prefix=self._line_prefix)
        body = HSplit([
            Window(ChatControl(self), wrap_lines=False, always_hide_cursor=True),
            Window(height=1, char="─", style=f"fg:{accent}"),
            input_window,
            Window(height=1, char="─", style=f"fg:{accent}"),
            Window(FormattedTextControl(self.footer), height=self._footer_height),
        ])
        root = FloatContainer(body, floats=[
            Float(xcursor=True, ycursor=True, content=CompletionsMenu(max_height=8, scroll_offset=1))])
        self.app = Application(
            layout=Layout(root, focused_element=input_window), key_bindings=self._bindings(),
            full_screen=True, mouse_support=True, refresh_interval=0.5,
            style=Style.from_dict({"footer": self.theme["muted"], "footer.hint": self.theme["warning"]}),
            color_depth=_color_depth(), input=self.pt_input, output=self.pt_output,
        )
        self.app.ttimeoutlen, self.app.timeoutlen = 0.1, 0.4   # Esc 单按更快生效；Esc Enter 仍可换行
        return self.app

    # ---------- 收消息 ----------
    async def reader(self):
        while True:
            msg = await self.client.recv()
            if msg is None:
                msg = {"type": "_closed"}
            if msg.get("type") in ("reply", "error"):
                self.notice = ""
            if msg.get("type") == "catalog":           # 开关了扩展：补全跟着变
                self.view.names, self.buffer.completer = msg.get("names") or {}, SlashCompleter(msg.get("commands") or [])
                continue
            if msg.get("type") == "input_returned":
                self.restore_input([str(t) for t in msg.get("texts") or []])
            await self.emit(self.view.handle(msg))
            await self.settle_choice(msg)
            self._invalidate()
            if self.view.closed and (msg["type"] == "bye" or not await self.reconnect()):
                return

    async def reconnect(self) -> bool:
        """网关意外停了，守护进程会把它拉起来：等它，连上就接着用。"""
        until = time.monotonic() + self.back_within
        while time.monotonic() < until:
            await asyncio.sleep(1)
            try:
                self.client = await connect(self.home, client="tui")
            except (GatewayOffline, GatewayRejected):
                continue
            self._welcomed()
            self.view.closed = False
            await self.emit([Text("重新连上了。", style=self.theme["muted"])])
            await self.client.send({"type": "ready"})
            return True
        await self.emit([Text("网关一直没有起来。orbit status 看原因，orbit start 之后再运行 orbit。", style=self.theme["error"])])
        return False

    def _welcomed(self):
        welcome = self.client.welcome
        features = welcome.get("features") or []
        self.can_choose, self.keeps = "if_busy" in features, "keeps" in features
        self.view.status, self.view.names = welcome.get("status") or {}, welcome.get("names") or {}
        self.port = self.client.state.get("port")
        if self.buffer is not None:
            self.buffer.completer = SlashCompleter(welcome.get("commands") or [])

    # ---------- 主循环 ----------
    def _header(self) -> list:
        th = self.theme
        return [Group(
            Text.assemble(("Orbit", f"bold {th['accent']}"), ("  Keep your focus. I’ll keep the orbit.", th["muted"])),
            Text("Enter 发送 · Ctrl+J 换行 · Esc 中断 · Ctrl+C 清空/退出 · 滚轮 / PageUp 翻看 · "
                 "Shift+拖选 复制（松开即复制）· /copy 复制上一条回复 · /exit 退出", style=th["muted"]),
            Text(f"已连接网关 127.0.0.1:{self.port}，运行中也可以继续输入" + (
                "：发送时选打断当前任务，还是排到下一轮。" if self.can_choose
                else "。网关还是更新前的版本，重启后（orbit stop、orbit start）才能选打断还是排队。"), style=th["muted"]),
        )]

    async def run(self) -> int:
        try:
            self.client = await connect(self.home, client="tui")
        except (GatewayOffline, GatewayRejected) as e:
            Console().print(Text(str(e), style="red"))
            return 1
        self._welcomed()
        self.home.mkdir(parents=True, exist_ok=True)
        app = self.build(self.client.welcome.get("commands") or [])
        await self.emit(self._header())
        await self.client.send({"type": "ready"})
        reader = asyncio.create_task(self.reader())
        try:
            await app.run_async()
        finally:
            reader.cancel()
            await self.client.close()
        if self.view.closed:
            Console().print(Text("网关断开了连接。orbit start 之后再运行 orbit。", style="yellow"))
        return 0


def _color_depth():
    """Windows Terminal / VS Code 终端都支持真彩色；别的终端交给 prompt_toolkit 自己判断。"""
    if os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM") in ("vscode",) \
            or os.environ.get("COLORTERM") in ("truecolor", "24bit"):
        return ColorDepth.TRUE_COLOR
    return None


def run_tui(home) -> int:
    try:
        return asyncio.run(Tui(home).run())
    except KeyboardInterrupt:
        return 0


__all__ = ["Tui", "View", "ChatControl", "SlashCompleter", "render_ansi", "run_tui"]
