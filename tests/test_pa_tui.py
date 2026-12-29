"""pa 的 TUI（D55 / D59 / D60）：渲染状态在 View 里，不需要真终端就能测。

D60（12-09 实机反馈）：输入框常驻在最下面，Agent 回复打印在它上方；运行中也能输入，Esc 中断，
审批用 y / t / n 直接作答。这里驱动 View / Tui，检查定稿块的顺序、底色和 Live 区的内容。
"""
import asyncio

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from rich.cells import cell_len
from rich.color import Color
from rich.console import Console
from rich.text import Text

from myagent.pa import ALIASES
from myagent.pa.theme import THEMES, assistant_block, load_theme, tool_block, user_block
from myagent.pa.tui import ChatControl, SlashCompleter, Tui, View, render_ansi


class FakeClient:
    def __init__(self):
        self.sent = []

    async def send(self, obj):
        self.sent.append(obj)


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _tui(tmp_path):
    tui = Tui(tmp_path)
    tui.client = FakeClient()
    tui.emitted = []                     # 定稿块收集起来，不打印
    tui.view = View(THEMES["dark"], clock=Clock())
    tui.theme = THEMES["dark"]
    return tui


def _text(blocks, width=100) -> str:
    return render_ansi(blocks, width, color_system=None)


def _segments(renderable, width=60):
    con = Console(width=width, force_terminal=True, color_system="truecolor", record=True)
    con.print(renderable)
    return [s for s in con._record_buffer if s.text.strip()]


def _bg(seg):
    return seg.style.bgcolor if seg.style else None


def _feed(tui, msgs):
    async def run():
        for m in msgs:
            await tui.emit(tui.view.handle(m))
    asyncio.run(run())


# ---------- 一轮对话的定稿顺序 ----------
def test_stream_tools_and_reply_are_committed_in_order(tmp_path):
    tui = _tui(tmp_path)
    asyncio.run(tui.submit("我记了几笔账？"))
    assert [(m["type"], m["text"]) for m in tui.client.sent] == [("input", "我记了几笔账？")] and tui.view.running
    _feed(tui, [
        {"type": "delta", "kind": "thinking", "text": "想一想"},
        {"type": "delta", "kind": "text", "text": "我先查一下。"},
        {"type": "tool_start", "name": "ledger_list", "args": {}},
        {"type": "tool_end", "name": "ledger_list", "result": "最近 2 笔（总共 2 笔）", "is_error": False},
        {"type": "delta", "kind": "text", "text": "你一共记了 **2** 笔。"},
        {"type": "reply", "text": "你一共记了 **2** 笔。\n\n[附注] skill 失败"},
    ])
    out = _text(tui.emitted)
    assert out.index("我记了几笔账") < out.index("我先查一下") < out.index("ledger_list") \
        < out.index("你一共记了") < out.index("[附注] skill 失败")
    assert "想一想" not in out                                         # 思考过程不进滚动历史
    assert not tui.view.running and tui.view.live() == []


def test_roles_have_distinct_backgrounds():
    th = THEMES["dark"]
    assert all(_bg(s) == Color.parse(th["user_bg"]) for s in _segments(user_block("帮我看看这个月的账", th)))
    assert all(_bg(s) is None for s in _segments(assistant_block("本月共 **2** 笔：\n- 餐饮 85.75")))
    for state, key in (("pending", "tool_pending_bg"), ("success", "tool_success_bg"), ("error", "tool_error_bg")):
        segs = _segments(tool_block("ledger_list", {"limit": 5}, th, state=state, result="a\nb\nc\nd\ne\nf"))
        assert all(_bg(s) == Color.parse(th[key]) for s in segs), state
    text = "".join(s.text for s in _segments(tool_block("x", {}, th, state="success", result="1\n2\n3\n4\n5\n6")))
    assert "✓ 1" in text and "还有 2 行" in text


def test_live_area_shows_stream_pending_tools_and_waiting(tmp_path):
    tui = _tui(tmp_path)
    clock = tui.view.clock
    asyncio.run(tui.submit("帮我查论文"))
    assert tui.view.live() == []                                       # 不到 1 秒不提示
    clock.t += 3
    assert "等待网关…（3s）" in _text(tui.view.live()) and "可以继续输入" in _text(tui.view.live())
    _feed(tui, [{"type": "tool_start", "name": "arxiv_search", "args": {"query": "agent"}},
                {"type": "delta", "kind": "text", "text": "正在看第一篇"}])
    live = _text(tui.view.live())
    assert "等待网关" not in live and "arxiv_search" in live and "运行中" in live and "正在看第一篇" in live
    assert "运行中" in tui.view.footer_hint() and "Esc 中断" in tui.view.footer_hint()
    # 中断：没等到结果的工具按失败定稿
    _feed(tui, [{"type": "reply", "text": "[已停止]"}])
    out = _text(tui.emitted)
    assert "arxiv_search" in out and "已停止" in out and "✗" in out and "正在看第一篇" in out


def _visible(tui, width=60, height=8) -> list[str]:
    content = ChatControl(tui).create_content(width, height)
    return ["".join(t for _, t in content.get_line(i)) for i in range(content.line_count)]


def test_chat_area_follows_tail_and_scrolls_independently(tmp_path):
    """全屏：对话区自己滚动，输入框和状态栏不动。默认跟着最新内容走；往上翻时来了新内容画面不跳。"""
    tui = _tui(tmp_path)
    asyncio.run(tui.emit([Text("\n".join(f"第 {i} 行" for i in range(1, 41)))]))   # Markdown 会把相邻行并成一段
    shown = _visible(tui)
    assert len(shown) == 8 and "第 40 行" in shown[-1]                  # 跟着最新内容
    tui.scroll_by(10)
    shown = _visible(tui)
    assert "第 30 行" in shown[-1] and "正在看更早的内容" in tui._hint()
    asyncio.run(tui.emit([assistant_block("新来的一行")]))
    assert _visible(tui) == shown                                       # 往上翻着：新内容不把画面顶走
    tui.scroll_by(-1000)
    assert "新来的一行" in _visible(tui)[-1] and tui.scroll == 0
    tui.scroll_by(1000)
    assert "第 1 行" in "".join(_visible(tui))                          # 翻到顶为止
    asyncio.run(tui.submit("我发一条"))
    assert tui.scroll == 0 and "我发一条" in "".join(_visible(tui))   # 发消息就回到底部


def test_chat_area_includes_live_stream_and_relayouts_on_resize(tmp_path):
    tui = _tui(tmp_path)
    _feed(tui, [{"type": "delta", "kind": "text", "text": "正在流式输出的一段话"},
                {"type": "tool_start", "name": "arxiv_search", "args": {}}])
    text = "".join(_visible(tui, height=30))
    assert "正在流式输出的一段话" in text and "arxiv_search" in text and "运行中" in text
    narrow = _visible(tui, width=30, height=30)
    assert max(len(line) for line in narrow) <= 30                      # 按新宽度重新排版


# ---------- 运行中也能输入；审批；中断 ----------
def test_can_type_while_running_and_answer_approval_inline(tmp_path):
    tui = _tui(tmp_path)
    asyncio.run(tui.submit("帮我撤销最近一笔"))
    _feed(tui, [{"type": "tool_start", "name": "ledger_undo", "args": {}},
                {"type": "approval_request", "id": "a1", "tool": "ledger_undo", "summary": "ledger_undo {}",
                 "allow_task_grant": False}])
    assert "需要审批" in _text(tui.view.live()) and "等待审批" in tui.view.footer_hint()
    asyncio.run(tui.answer("t"))                                       # 这个请求不允许“本任务内总是允许”
    assert tui.view.approval is not None
    asyncio.run(tui.answer("y"))
    assert {"type": "approval", "id": "a1", "choice": "once"} in tui.client.sent and tui.view.approval is None
    asyncio.run(tui.stop())
    assert tui.client.sent[-1] == {"type": "stop"}
    assert "已允许一次" in _text(tui.emitted)


def test_a_question_from_the_background_outlives_the_turn(tmp_path):
    """后台的活问的（D98）：不算这一轮在跑，这一轮回完了它还等着；和这一轮的审批撞上时一个一个答。"""
    tui = _tui(tmp_path)
    aside = {"type": "approval_request", "id": "b1", "tool": "沙箱要连一个网站", "summary": "想连 data.example.com", "allow_task_grant": True,
             "labels": {"once": "只这次任务", "task": "这个项目以后都行"}, "aside": True}
    _feed(tui, [aside])
    assert tui.view.approval["id"] == "b1" and not tui.view.running
    asyncio.run(tui.submit("撤销最近一笔"))
    _feed(tui, [{"type": "approval_request", "id": "a1", "tool": "ledger_undo", "summary": "ledger_undo {}", "allow_task_grant": False},
                {"type": "reply", "text": "没有批准，先不撤"}])
    assert [a["id"] for a in tui.view.asks] == ["b1"] and not tui.view.running
    asyncio.run(tui.answer("t"))
    assert tui.client.sent[-1] == {"type": "approval", "id": "b1", "choice": "task"} and tui.view.approval is None and "这个项目以后都行" in _text(tui.emitted)


def test_ctrl_c_clears_then_stops_then_exits(tmp_path):
    tui = _tui(tmp_path)
    buf = Buffer()
    buf.text = "写了一半"
    assert tui.on_ctrl_c(buf) == "clear" and buf.text == ""
    tui.view.running = True

    async def run():
        assert tui.on_ctrl_c(buf) == "stop"
        await asyncio.sleep(0)
    asyncio.run(run())
    assert tui.client.sent[-1] == {"type": "stop"}
    tui.view.running = False
    assert tui.on_ctrl_c(buf) == "arm" and "再按一次" in tui.notice
    assert tui.on_ctrl_c(buf) == "exit"


def test_errors_proactive_notice_and_disconnect(tmp_path):
    tui = _tui(tmp_path)
    tui.view.names = {"feishu": "飞书"}
    _feed(tui, [{"type": "error", "text": "飞书上有任务在运行"},
                {"type": "proactive", "text": "⏰ 提醒：继续优化 PA", "source": "继续优化", "mirror": True, "via": "feishu"},
                {"type": "proactive", "text": "⏰ 提醒：喝水", "source": "喝水", "mirror": False, "missed": "feishu"},
                {"type": "relay", "role": "user", "text": "在吗", "via": "feishu"},
                {"type": "status", "recall": True, "remote": "feishu"}])
    assert "飞书在线" in "".join(x[1] for x in tui.footer())
    _feed(tui, [{"type": "_closed"}])
    out = _text(tui.emitted)
    assert "飞书上有任务在运行" in out and "提醒（飞书已发，这里是副本）" in out and "提醒（飞书没发出去，先在这里提醒你）" in out and "飞书上开始了一轮对话" in out
    assert "网关断开" in out and tui.view.closed and tui.view.status["recall"]
    assert "网关已断开" in "".join(t for _, t in tui.footer())
    assert asyncio.run(tui.submit("还能发吗")) is True and "发不出去" in tui.notice
    assert tui.client.sent == []                                        # 断开后不再往外发


def test_local_commands_are_not_sent(tmp_path):
    tui = _tui(tmp_path)
    assert asyncio.run(tui.submit("/exit")) is False
    assert asyncio.run(tui.submit("   ")) is True
    assert tui.client.sent == []


# ---------- 补全、别名、主题 ----------
def test_completer_and_aliases():
    comp = SlashCompleter([{"cmd": "/trip", "desc": "行程规划"}, {"cmd": "/task", "desc": "任务"}])
    got = [c.text for c in comp.get_completions(Document("/t"), None)]
    assert got == ["/trip", "/task"]
    assert [c.text for c in comp.get_completions(Document("/ex"), None)] == ["/exit"]
    assert list(comp.get_completions(Document("你好 /t"), None)) == []
    assert ALIASES["ledger"] == "/记账" and len(ALIASES) == 7


def test_theme_selection(monkeypatch):
    monkeypatch.setenv("PA_THEME", "light")
    assert load_theme() == THEMES["light"]
    monkeypatch.setenv("PA_THEME", "neon")
    assert load_theme() == THEMES["dark"]                                # 不认识的名字回退到 dark
    assert set(THEMES["dark"]) == set(THEMES["light"])                   # 两套主题的键一致


def test_theme_colors_parse_in_rich_and_prompt_toolkit():
    """12-09 真终端冒烟：rich 的颜色名（grey58）prompt_toolkit 不认，状态栏样式一建就抛 ValueError。"""
    from prompt_toolkit.styles import Style
    for name, th in THEMES.items():
        for key, val in th.items():
            Color.parse(val)
            Style.from_dict({"x": val})
            assert val.startswith("#") and len(val) == 7, (name, key)


# ---------- 确认卡片与复制（D64） ----------
def test_card_inline_choose_hide_reopen_and_result(tmp_path):
    tui = _tui(tmp_path)
    card = {"type": "card", "id": "c1", "title": "Playbook 复盘预览：GPU 排错", "text": "## 触发场景\n- 容器里 CUDA 不可用",
            "buttons": ["确认写入 Playbook", "丢弃"]}
    _feed(tui, [card])
    assert tui.view.card["id"] == "c1" and "按 1-2 选择" in tui.view.footer_hint()
    inline = _text(tui.emitted)                                            # 只贴在对话流里，没有浮层
    assert "容器里 CUDA 不可用" in inline and "[1] 确认写入 Playbook" in inline and "[2] 丢弃" in inline
    assert "Esc 收起" in tui.view.footer_hint()
    tui.hide_card()
    assert tui.view.card is None and "/card" in tui.notice
    asyncio.run(tui.submit("/card"))
    assert tui.view.card["id"] == "c1" and tui.client.sent == []          # /card 是本地命令
    assert _text(tui.emitted).count("[1] 确认写入 Playbook") == 2          # 在底部重新贴一份，不用往上翻
    asyncio.run(tui.choose_card(5))                                        # 没有第 6 个按钮
    assert tui.client.sent == []
    asyncio.run(tui.choose_card(0))
    assert tui.client.sent == [{"type": "card_action", "card": "c1", "index": 0}] and tui.view.card is None
    _feed(tui, [{"type": "card_result", "card": "c1", "text": "已写入 Vault：Playbooks/GPU 排错.md"}])
    out = _text(tui.emitted)
    assert "你选择了「确认写入 Playbook」" in out and "已写入 Vault" in out
    assert asyncio.run(tui.submit("/card")) and "没有待处理" in tui.notice


def test_card_without_buttons_is_plain_and_approval_takes_priority(tmp_path):
    tui = _tui(tmp_path)
    _feed(tui, [{"type": "card", "text": "旧网关发来的纯文本卡片"}])
    assert tui.view.card is None and "旧网关发来的纯文本卡片" in _text(tui.emitted)
    _feed(tui, [{"type": "card", "id": "c2", "title": "行程预览", "text": "x", "buttons": ["确认", "丢弃"]},
                {"type": "approval_request", "id": "a1", "tool": "ledger_undo", "summary": "s", "allow_task_grant": False}])
    assert "等待审批" in tui.view.footer_hint()                           # 审批优先：数字键 / Esc 先给审批


def test_copy_last_reply_nth_and_all(tmp_path):
    tui = _tui(tmp_path)
    copied = []
    tui.copier = copied.append
    assert "还没有可以复制" in tui.copy()
    asyncio.run(tui.submit("你好"))
    _feed(tui, [{"type": "reply", "text": "第一条回复"}])
    asyncio.run(tui.submit("再来"))
    _feed(tui, [{"type": "delta", "text": "第二条"}, {"type": "reply", "text": "第二条回复"},
                {"type": "reply", "text": "[已停止]"}])
    asyncio.run(tui.submit("/copy"))
    assert copied[-1] == "第二条回复" and "已复制" in tui.notice
    asyncio.run(tui.submit("/copy 2"))
    assert copied[-1] == "第一条回复"
    asyncio.run(tui.submit("/copy all"))
    assert copied[-1].startswith("我：你好") and "PA：第二条回复" in copied[-1] and "[已停止]" not in copied[-1]
    assert not any(m.get("text", "").startswith("/copy") for m in tui.client.sent)   # 本地命令不发给网关

    from myagent.pa.clipboard import ClipboardError

    def broken(text):
        raise ClipboardError("没有剪贴板")
    tui.copier = broken
    assert "Shift" in tui.copy()


def _mouse(kind, x, y, button="left", shift=False):
    from prompt_toolkit.data_structures import Point
    from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType, MouseModifier
    btn = {"left": MouseButton.LEFT, "none": MouseButton.NONE}[button]
    return MouseEvent(Point(x=x, y=y), getattr(MouseEventType, kind), btn,
                      frozenset({MouseModifier.SHIFT}) if shift else frozenset())


def _row(tui, text, width=60, height=12) -> int:
    content = ChatControl(tui).create_content(width, height)
    rows = ["".join(f[1] for f in content.get_line(i)) for i in range(content.line_count)]
    return next(i for i, r in enumerate(rows) if text in r)


def test_shift_drag_selects_highlights_and_copies_on_release(tmp_path):
    """D64：按住 Shift 拖选对话区，松开即复制；不按 Shift 的点击清掉选区，滚轮照常翻页。"""
    tui = _tui(tmp_path)
    copied = []
    tui.copier = copied.append
    tui.shift_pressed = lambda ev: bool(ev.modifiers)        # 不读真键盘
    _feed(tui, [{"type": "reply", "text": "第一行：nvidia-smi 正常"}])
    chat = ChatControl(tui)
    y = _row(tui, "第一行")
    line = "".join(f[1] for f in tui._lines[tui._view_start + y])
    x0 = cell_len(line[:line.index("第一行")])

    assert chat.mouse_handler(_mouse("MOUSE_DOWN", x0, y)) is None and not tui.selecting   # 没按 Shift：不选
    chat.mouse_handler(_mouse("MOUSE_DOWN", x0, y, shift=True))
    chat.mouse_handler(_mouse("MOUSE_MOVE", x0 + 5, y))                                     # 第一行：（全角冒号占 2 列）
    rows = chat.create_content(60, 12)
    styles = [f[0] for f in rows.get_line(y) if f[1] in "第一行："]
    assert styles and all("reverse" in st for st in styles)                                  # 拖动中反色
    chat.mouse_handler(_mouse("MOUSE_UP", x0 + cell_len("第一行：nvidia-smi 正常") - 1, y, button="none"))
    assert copied == ["第一行：nvidia-smi 正常"] and "已复制" in tui.notice                  # 行尾补的空格去掉了

    chat.mouse_handler(_mouse("MOUSE_DOWN", 0, y))                                           # 普通点击：选区清掉
    assert tui.sel_anchor is None
    chat.mouse_handler(_mouse("MOUSE_DOWN", 0, 0, shift=True))
    chat.mouse_handler(_mouse("MOUSE_UP", 0, 0, button="none"))                              # 只点了一下空白：不复制
    assert len(copied) == 1 and tui.sel_anchor is None


def test_shift_drag_across_lines_and_release_outside_chat(tmp_path):
    tui = _tui(tmp_path)
    copied = []
    tui.copier = copied.append
    tui.shift_pressed = lambda ev: bool(ev.modifiers)
    _feed(tui, [{"type": "reply", "text": "甲乙丙\n\n丁戊己"}])
    chat = ChatControl(tui)
    y1, y2 = _row(tui, "甲乙丙"), _row(tui, "丁戊己")
    line1 = "".join(f[1] for f in tui._lines[tui._view_start + y1])
    x1 = cell_len(line1[:line1.index("乙")])
    line2 = "".join(f[1] for f in tui._lines[tui._view_start + y2])
    x2 = cell_len(line2[:line2.index("戊")])
    chat.mouse_handler(_mouse("MOUSE_DOWN", x2 + 1, y2, shift=True))     # 从下往上拖，起点落在“戊”的右半格
    chat.mouse_handler(_mouse("MOUSE_MOVE", x1, y1))
    chat.mouse_handler(_mouse("MOUSE_MOVE", 3, 1, button="none"))        # 在对话区外松开后移回来：照样收尾
    assert copied == ["乙丙\n\n丁戊"] and not tui.selecting
    chat.mouse_handler(_mouse("SCROLL_UP", 0, 0))                        # 滚轮不受影响
    assert tui.scroll >= 0


def test_shift_pressed_reads_mouse_modifier():
    from myagent.pa.tui import shift_pressed
    assert shift_pressed(_mouse("MOUSE_DOWN", 0, 0, shift=True)) is True
