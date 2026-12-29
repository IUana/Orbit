"""12-22 用户实测的五个问题：下载 / clone 看不到进度、学习目录遍历失败、Esc 丢掉插话、确认卡片压住内容、
确认卡片抢在回复之前弹出。全部离线；进度那几条真的起 shell 子进程（不联网）。"""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

from helpers import call, make_gateway
from myagent.agent import Agent
from myagent.llm import FakeLLM
from myagent.personal.approval import ApprovalRequest
from myagent.personal.channels import FakeChannel, Inbound
from myagent.personal.ptools import glob_regex, make_note_tools
from myagent.progress import collapse_cr, parse_progress, with_git_progress
from myagent.session import Session
from myagent.tools import Tool, ToolError, make_tools, params
from test_local_channel import boot, next_of, shutdown
from test_pa_tui import _feed, _text, _tui


# ---------------- 1. 下载 / clone 的实时进度 ----------------
def test_parse_git_curl_and_generic_progress():
    assert parse_progress("Receiving objects:  45% (450/1000), 12.30 MiB | 2.10 MiB/s") == ("接收对象 · 12.30 MiB · 2.10 MiB/s", 45)
    assert parse_progress("remote: Counting objects:  38% (184/482)        ") == ("清点对象", 38)
    # curl 8.19（12-22 本机实测的格式）和旧版列宽
    assert parse_progress(" 27  8.00M  27  2.19M   0      0  2.18M      0   00:03   00:01   00:02  2.18M") == ("已下载 2.19M / 8.00M · 2.18M/s", 27)
    assert parse_progress(" 27 8192k   27 2240k    0     0  2180k      0  0:00:03  0:00:01  0:00:02 2180k")[1] == 27
    assert parse_progress("  0      0   0  2.19M   0      0  2.18M      0  --:--:-- 00:01  --:--:-- 2.18M") == ("已下载 2.19M · 2.18M/s", None)
    # 没有 Content-Length 时 curl 第一列一直写 100%（12-22 实测），不能显示成“已完成”
    assert parse_progress("100  2.75M   0  2.75M   0      0  2.73M      0           00:01          2.73M") == ("已下载 2.75M · 2.73M/s", None)
    assert parse_progress("model.bin:  63%|██████▎   | 63/100") [1] == 63
    assert parse_progress("一共 482 个对象") is None and parse_progress("涨了 300%") is None


def test_git_progress_flag_only_at_command_position():
    f = with_git_progress
    assert f("git clone https://x/y.git") == "git clone --progress https://x/y.git"
    assert f("cd a; git -C b pull && git fetch origin") == "cd a; git -C b pull --progress && git fetch --progress origin"
    for same in ("git clone --progress u", "git clone -q u", 'git commit -m "修 git clone 的进度; git clone x"',
                 "git status", "echo git clone x", "git log --grep clone"):
        assert f(same) == same


def test_collapse_cr_keeps_only_final_state():
    raw = "Cloning into 'x'...\nReceiving objects:   1% (1/9)\rReceiving objects: 100% (9/9), done.\nok\n"
    assert collapse_cr(raw) == "Cloning into 'x'...\nReceiving objects: 100% (9/9), done.\nok\n"


def _script(tmp, body) -> str:
    """在当前 shell 里跑一段 Python 的命令行。"""
    p = Path(tmp) / "job.py"
    p.write_text("import sys, time\n" + body, encoding="utf-8")
    return f'& "{sys.executable}" "{p}"' if os.name == "nt" else f'"{sys.executable}" "{p}"'


def _run_shell(tmp, command, **args):
    """经过完整的 Agent 循环跑一条 shell，返回 (按时间记下的事件, 工具结果)。"""
    events = []

    async def main():
        llm = FakeLLM([{"content": None, "tool_calls": [call("1", "shell", command=command, **args)]}, {"content": "好了"}])
        agent = Agent(llm, make_tools(Path(tmp)), Session(Path(tmp) / "s.jsonl"), "sys")
        agent.on("event", lambda t, d: events.append((time.monotonic(), t, d)))
        await agent.run("下载")
        return next(m["content"] for m in agent.session.messages() if m["role"] == "tool")
    return events, asyncio.run(main())


def test_shell_streams_progress_live_and_result_stays_small(tmp_path):
    cmd = _script(tmp_path, "for i in range(0, 101, 20):\n"
                            "    sys.stderr.write(f'\\rReceiving objects: {i:3d}% ({i}/100)'); sys.stderr.flush(); time.sleep(0.25)\n"
                            "print('\\ndone')\n")
    events, result = _run_shell(tmp_path, cmd)
    prog = [(t, d) for t, k, d in events if k == "tool_progress"]
    end = next(t for t, k, _ in events if k == "tool_end")
    assert len(prog) >= 4 and prog[0][1]["name"] == "shell" and prog[0][1]["text"] == "接收对象"
    assert [d["percent"] for _, d in prog] == sorted(d["percent"] for _, d in prog)
    assert end - prog[0][0] > 0.6                          # 边跑边报，不是结束后一次性补
    assert result.count("Receiving objects") == 1 and "100%" in result    # 模型只看到最后的状态


def test_download_without_percent_reports_file_size(tmp_path):
    body = "f = open('big.bin', 'wb')\nfor _ in range(4):\n    f.write(b'x' * 500_000); f.flush(); time.sleep(0.4)\n"
    cmd = f"{_script(tmp_path, body)} # -OutFile big.bin"      # 注释里带 -OutFile：和 Invoke-WebRequest 一样只有文件在长
    events, _ = _run_shell(tmp_path, cmd)
    texts = [d["text"] for _, k, d in events if k == "tool_progress"]
    assert texts and all(t.startswith("已下载 ") and d is None for t, d in
                         ((d["text"], d["percent"]) for _, k, d in events if k == "tool_progress"))


def test_timeout_spares_advancing_download_but_not_a_silent_command(tmp_path):
    shell = make_tools(tmp_path)["shell"]
    moving = _script(tmp_path, "for i in range(8):\n    print(f'{i*10}%', flush=True); time.sleep(0.3)\n")
    assert "70%" in asyncio.run(shell.call(command=moving, timeout=1))
    silent = _script(tmp_path, "time.sleep(20)\n")
    t0 = time.monotonic()
    with pytest.raises(ToolError, match="超时"):
        asyncio.run(shell.call(command=silent, timeout=1))
    assert time.monotonic() - t0 < 8


def test_stop_kills_the_whole_process_tree(tmp_path):
    """Esc 之后下载不能还在后台跑：以前只杀了 PowerShell，它启动的 git / curl 继续下。"""
    log = tmp_path / "beat.txt"
    cmd = _script(tmp_path, f"while True:\n    open(r'{log}', 'a').write('x'); time.sleep(0.1)\n")

    async def main():
        task = asyncio.create_task(make_tools(tmp_path)["shell"].call(command=cmd, timeout=60))
        for _ in range(80):
            if log.exists():
                break
            await asyncio.sleep(0.1)
        assert log.exists()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        size = log.stat().st_size
        await asyncio.sleep(0.6)
        assert log.stat().st_size == size
    asyncio.run(main())


def test_tui_shows_progress_bar_in_running_tool(tmp_path):
    tui = _tui(tmp_path)
    _feed(tui, [{"type": "tool_start", "name": "delegate_coding", "args": {}},
                {"type": "tool_start", "name": "shell", "args": {"command": "git clone x"}},
                {"type": "tool_progress", "name": "shell", "text": "接收对象 · 3 MiB", "percent": 50}])
    live = _text(tui.view.live())
    assert "█" * 12 + "░" * 12 in live and "50%" in live and "接收对象 · 3 MiB" in live
    _feed(tui, [{"type": "tool_progress", "name": "shell", "text": "已下载 3 MB", "percent": None}])
    assert "↓ 已下载 3 MB" in _text(tui.view.live())
    _feed(tui, [{"type": "tool_end", "name": "shell", "result": "ok", "is_error": False}])
    assert "已下载" not in _text(tui.view.live())


# ---------------- 2. 学习目录遍历 ----------------
def _broken_dir(parent: Path):
    """一个指向不存在目标的目录链接：pnpm 的 node_modules 里就有，scandir 会抛 FileNotFoundError。"""
    target, link = parent / "gone", parent / "broken"
    target.mkdir()
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)
    target.rmdir()


def test_notes_survive_broken_links_and_skip_node_modules(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "z").mkdir()
    (tmp_path / "a" / "one.md").write_text("学习者画像 笔记", encoding="utf-8")
    (tmp_path / "z" / "two.md").write_text("学习者画像 二", encoding="utf-8")
    _broken_dir(tmp_path)
    deep = tmp_path / "ResumeEditor" / "node_modules" / "pkg"
    deep.mkdir(parents=True)
    (deep / "README.md").write_text("学习者画像 不该出现", encoding="utf-8")
    tools = {t.name: t for t in make_note_tools([tmp_path], None)}
    hits = asyncio.run(tools["search_notes"].call(query="学习者画像"))
    assert "one.md:1" in hits and "two.md:1" in hits and "node_modules" not in hits
    listed = asyncio.run(tools["list_notes"].call())
    assert "one.md" in listed and "two.md" in listed and "node_modules" not in listed
    assert "README.md" in asyncio.run(tools["list_notes"].call(pattern="**/node_modules/**/*.md"))   # 点名要就给


def test_search_skips_unreadable_file(tmp_path, monkeypatch):
    (tmp_path / "bad.md").write_text("关键词", encoding="utf-8")
    (tmp_path / "good.md").write_text("关键词", encoding="utf-8")
    real = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: (_ for _ in ()).throw(FileNotFoundError(3, "x"))
                        if self.name == "bad.md" else real(self, *a, **k))
    tools = {t.name: t for t in make_note_tools([tmp_path], None)}
    assert asyncio.run(tools["search_notes"].call(query="关键词")).count("关键词") == 1


@pytest.mark.parametrize("pattern", ["**/*.md", "*.md", "a/*.md", "a/**/*.md", "**/[xy]?.md", "**/b/*", "a\\b\\*.md", "[!x]*.md"])
def test_glob_matches_pathlib_on_a_clean_tree(tmp_path, pattern):
    for rel in ("top.md", "x1.md", "a/x1.md", "a/b/y2.md", "a/b/c/z.md", "a/b/n.txt", "c.d/e+f.md"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
    want = {f.relative_to(tmp_path).as_posix() for f in tmp_path.glob(pattern.replace("\\", "/")) if f.is_file()}
    rx = glob_regex(pattern)
    got = {f.relative_to(tmp_path).as_posix() for f in tmp_path.rglob("*") if f.is_file()
           and rx.fullmatch(f.relative_to(tmp_path).as_posix())}
    assert got == want and want


# ---------------- 3. Esc 不丢插话 ----------------
def _forever_gateway(tmp, channel, script=None):
    async def forever():
        await asyncio.sleep(60)
    gw, llm, memory, _, chans = make_gateway(tmp, script or [{"content": None, "tool_calls": [call("1", "forever")]}],
                                             channels={channel.name: channel})
    gw.tools["forever"] = Tool("forever", "", params([]), forever, read_only=True)
    return gw


class InputChannel(FakeChannel):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.returned = []

    async def return_input(self, texts):
        self.returned.append((len(self.replies), texts))


def test_stop_returns_unprocessed_message_instead_of_logging_it():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ch = InputChannel("fake")
        gw = _forever_gateway(tmp, ch)

        async def main():
            await gw.handle(Inbound("fake", "跑"))
            await asyncio.sleep(0.05)
            await gw.handle(Inbound("fake", "等等，换个方向"))
            assert gw.stop_run() is True
            await asyncio.gather(gw.main_task, return_exceptions=True)
        asyncio.run(main())
        assert ch.replies == ["[已停止]"] and ch.returned == [(1, ["等等，换个方向"])]
        assert [t["text"] for t in gw.main.session.user_turns()] == ["跑"]      # 没写进日志：重发时不会重复
        assert gw.main.inbox == [] and gw.main.hold_inbox is False


def test_stop_without_input_box_still_logs_the_message():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ch = FakeChannel("fake")                    # 飞书：没有输入框可以退
        gw = _forever_gateway(tmp, ch)

        async def main():
            await gw.handle(Inbound("fake", "跑"))
            await asyncio.sleep(0.05)
            await gw.handle(Inbound("fake", "补一句"))
            await gw.handle(Inbound("fake", "/stop"))
            await asyncio.gather(gw.main_task, return_exceptions=True)
        asyncio.run(main())
        assert [t["text"] for t in gw.main.session.user_turns()] == ["跑", "补一句"]


def test_message_already_inserted_but_never_answered_is_returned(tmp_path):
    """插话在 step 边界进了日志，模型还没说完就被中断（派给 coder 时主会话里根本看不到它）。"""
    class Hang(FakeLLM):
        async def stream(self, messages, tools, on_delta=lambda k, t: None):
            if any(m.get("content") == "换个方向" for m in messages):
                await asyncio.sleep(60)
            return await super().stream(messages, tools, on_delta)

    async def main():
        llm = Hang([{"content": None, "tool_calls": [call("1", "note")]}, {"content": "x"}])
        agent = Agent(llm, {}, Session(tmp_path / "s.jsonl"), "sys", name="coder")
        agent.tools["note"] = Tool("note", "", params([]), lambda: agent.steer("换个方向") or "ok", read_only=True)
        task = asyncio.create_task(agent.run("干活"))
        await asyncio.sleep(0.05)
        agent.hold_inbox = True
        agent.steer("再补一句")
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert agent.take_unanswered() == ["换个方向", "再补一句"] and agent.take_unanswered() == []
    asyncio.run(main())


def _drive_tui(tmp_path, keys, msgs=(), running=True):
    """真的起一个全屏 Application，用管道当键盘。返回 tui。"""
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output import DummyOutput

    async def main():
        with create_pipe_input() as inp:
            tui = _tui(tmp_path)
            tui.pt_input, tui.pt_output = inp, DummyOutput()
            app = tui.build([])
            run = asyncio.create_task(app.run_async())
            await asyncio.sleep(0.1)
            if running:
                tui.view.on_sent()
            for m in msgs:
                await tui.emit(tui.view.handle(m))
            for k in keys:
                inp.send_text(k)
                await asyncio.sleep(0.6 if k == "\x1b" else 0.1)      # Esc 要等组合键超时
            text = tui.buffer.text
            app.exit()
            await run
            return tui, text
    return asyncio.run(main())


def test_esc_interrupts_and_keeps_the_draft(tmp_path):
    tui, text = _drive_tui(tmp_path, ["还没按回车的草稿", "\x1b"])
    assert tui.client.sent == [{"type": "stop"}] and text == "还没按回车的草稿"


def test_returned_message_goes_before_the_draft(tmp_path):
    tui, _ = _drive_tui(tmp_path, [])
    tui.buffer.text = "草稿"
    tui.restore_input(["第一条", "第二条"])
    assert tui.buffer.text == "第一条\n第二条\n草稿" and "放回输入框" in tui.notice


def test_tui_esc_round_trip_over_real_socket(tmp_path):
    """整条链路：TUI 发插话 → Esc → 网关退回 → 输入框里还在。"""
    async def main():
        from prompt_toolkit.output import DummyOutput

        from myagent.pa.client import connect
        from myagent.pa.tui import Tui
        gw, llm, home, task = await boot(tmp_path, [{"content": None, "tool_calls": [call("1", "forever")]}])

        async def forever():
            await asyncio.sleep(60)
        gw.tools["forever"] = Tool("forever", "", params([]), forever, read_only=True)
        tui = Tui(home, pt_output=DummyOutput())
        tui.build([])
        tui.client = await connect(home, client="tui")
        reader = asyncio.create_task(tui.reader())
        await tui.submit("开始")
        await asyncio.sleep(0.2)
        await tui.submit("看到跑偏了，改成 B")
        await asyncio.sleep(0.1)
        await tui.stop()
        for _ in range(50):
            if tui.buffer.text:
                break
            await asyncio.sleep(0.05)
        assert tui.buffer.text == "看到跑偏了，改成 B" and not tui.view.running
        reader.cancel()
        await tui.client.close()
        await shutdown(gw, task)
    asyncio.run(main())


# ---------------- 4 / 5. 确认卡片：不遮挡、跟在回复后面 ----------------
CARD = {"type": "card", "id": "c1", "title": "Spot 预览", "text": "正文", "buttons": ["确认写入", "丢弃"]}


def test_card_has_no_overlay_and_digits_type_when_input_not_empty(tmp_path):
    tui, text = _drive_tui(tmp_path, ["午饭 ", "1", "2"], [CARD], running=False)
    assert text == "午饭 12" and tui.client.sent == [] and tui.view.card      # 输入框有字：数字就是打字
    floats = tui.app.layout.container.floats
    assert len(floats) == 1 and floats[0].xcursor                              # 只剩跟着光标的补全菜单，没有居中浮层


def test_digit_picks_card_when_input_empty_and_esc_prefers_stopping_the_run(tmp_path):
    tui, _ = _drive_tui(tmp_path, ["1"], [CARD], running=False)
    assert tui.client.sent == [{"type": "card_action", "card": "c1", "index": 0}]
    tui, _ = _drive_tui(tmp_path / "b", ["\x1b"], [CARD], running=True)
    assert tui.client.sent == [{"type": "stop"}] and tui.view.card
    tui, _ = _drive_tui(tmp_path / "c", ["\x1b"], [CARD], running=False)
    assert tui.client.sent == [] and tui.view.card is None and tui.view.card_hidden


def _card(text):
    return {"header": {"title": {"content": text}}, "elements": [
        {"tag": "markdown", "content": text},
        {"tag": "button", "text": {"content": "确认"}, "value": {"kind": "x"}}]}


async def _order(client, last, stop_after=0.2):
    """收消息直到 last 类型出现，再多等一会儿；返回类型顺序。"""
    seen = []
    while True:
        try:
            msg = await asyncio.wait_for(client.recv(), 5 if last not in seen else stop_after)
        except asyncio.TimeoutError:
            return seen
        if msg["type"] in ("delta", "approval_request", "tool_start", "reply", "card"):
            seen.append(msg["type"])


def test_tool_cards_wait_for_the_reply_and_commands_too(tmp_path):
    from myagent.pa.client import connect, run_once

    async def main():
        gw, llm, home, task = await boot(tmp_path, [{"content": None, "tool_calls": [call("1", "show")]}, {"content": "草稿好了，看下面"}])

        async def show():
            return "ok" if await gw._show_card(_card("预览"), "文字版") else "no"
        gw.tools["show"] = Tool("show", "", params([]), show, read_only=True)
        c = await connect(home, client="desktop")
        await c.send({"type": "input", "text": "记下这个决定"})
        seen = await _order(c, "card")
        assert seen.index("reply") < seen.index("card") and seen.count("card") == 1

        # 斜杠命令：/沉淀 的卡片也在回复之后，回复里不再重复正文
        async def fake_spot(arg, *, channel=None):
            await gw._emit_card(gw.channels[channel], _card("Spot"), "文字版")
            return "已生成 Spot 预览"
        gw.ext.loaded["learning"].commands["/沉淀"] = lambda arg, channel: fake_spot(arg, channel=channel)
        await c.send({"type": "input", "text": "/沉淀 RAG"})
        assert await _order(c, "card") == ["reply", "card"]
        await c.close()
        # orbit cmd 收到 reply 就断开：卡片得在前面，不然收不到
        _, events = await run_once(home, "/沉淀 RAG")
        assert "card" in [e["type"] for e in events]
        await shutdown(gw, task)
    asyncio.run(main())


def test_card_survives_stop_and_send_failure():
    class Flaky(FakeChannel):
        async def send_card(self, card, text_fallback=""):
            raise RuntimeError("飞书 500")

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ch = Flaky("fake")
        gw = _forever_gateway(tmp, ch, [{"content": None, "tool_calls": [call("1", "show"), call("2", "forever")]}])

        async def show():
            await gw._show_card(_card("预览"), "发 /决定 confirm 1")
            return "ok"
        gw.tools["show"] = Tool("show", "", params([]), show, read_only=True)

        async def main():
            await gw.handle(Inbound("fake", "记"))
            await asyncio.sleep(0.05)
            gw.stop_run()
            await asyncio.gather(gw.main_task, return_exceptions=True)
        asyncio.run(main())
        assert ch.replies == ["[已停止]", "发 /决定 confirm 1"]


def test_words_before_approval_arrive_first_and_reach_feishu_card(tmp_path):
    from myagent.pa.client import connect

    async def main():
        script = [{"content": "我把这条记进 issue 文档。", "tool_calls": [call("1", "danger")]}, {"content": "记好了"}]
        gw, llm, home, task = await boot(tmp_path, script)
        gw.tools["danger"] = Tool("danger", "", params([]), lambda: "ok")
        c = await connect(home, client="desktop")
        await c.send({"type": "input", "text": "记一下"})
        words = ""
        while True:
            msg = await asyncio.wait_for(c.recv(), 5)
            words += msg.get("text", "") if msg["type"] == "delta" else ""
            if msg["type"] == "approval_request":
                break
        assert words == "我把这条记进 issue 文档。"
        await c.send({"type": "approval", "id": msg["id"], "choice": "once"})
        assert (await next_of(c, "reply"))["text"] == "记好了"
        await c.close()
        await shutdown(gw, task)
    asyncio.run(main())

    from myagent.extensions.feishu.channel import FeishuChannel
    ch = FeishuChannel.__new__(FeishuChannel)
    sent = []

    async def ask():
        ch.loop, ch.pending, ch.words = asyncio.get_running_loop(), {}, {}
        ch._create = lambda kind, card: (sent.append(card), ch.loop.call_soon_threadsafe(ch.pending["a1"].set_result, "once"))
        return await ch.ask_approval(ApprovalRequest("a1", "write_note", {}, "write_note {}", False, "我把这条记进 issue 文档。"))
    assert asyncio.run(ask()) == "once"
    assert sent[0]["elements"][0]["content"] == "我把这条记进 issue 文档。" and "write_note" in json.dumps(sent[0]["elements"][1])
