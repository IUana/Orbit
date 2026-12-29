"""D97 第 2 步“接着跑”：任务做到一半，程序被强行结束，重启后从断的地方接着做；查不出做没做完的先问。

模拟“被杀”：在那一刻把磁盘上的目录整个拷一份，从副本重新起一个网关。原来那个接着跑完也没关系，收尾碰不到副本。
"""
import asyncio
import json
import os
from datetime import datetime, timedelta

import pytest

from helpers import SLY, OfflineSources, call, coded, coding, freeze, make_gateway, plan_for
from myagent.extensions.coding.jobs import STATES
from myagent.extensions.travel.trips import active_trips
from myagent.llm import FakeLLM
from myagent.personal.channels import FakeChannel, Inbound
from myagent.personal.memory.db import Db
from myagent.personal.memory.store import MemoryStore
from myagent.personal.steps import STEP, Step
from myagent.personal.unfinished import FRESH, MAX_TRIES, RUNNING, UNFINISHED
from myagent.session import INTERRUPTED, NOT_STARTED, Session
from myagent.tools import Tool, params

QUIET = {"morning_brief": "off", "evening_checkin": "off"}
START = datetime(2026, 10, 25, 10, 0)


class Yes(FakeChannel):
    """什么都批准的用户。"""

    async def ask_approval(self, req):
        self.asked.append(req)
        return "once"


def boot(home, model=(), *, later=timedelta(0), add=None, **kw):
    """在这个目录上起一个网关，做启动时的对账。later：断了多久才起来。add(gw)：装上测试用的工具。"""
    kw = {"channels": {"fake": Yes()}, "start": START + later, **QUIET, **kw}
    gw, llm, _, clock, chans = make_gateway(home, model if callable(model) else list(model), **kw)
    if add:
        add(gw)
    gw.recovery.wait = 0.0
    gw.recovery.start()
    return gw, llm, clock, chans["fake"]


async def settle(gw):
    """像 run_forever 那样，把重启后要办的、收件箱里的都办完。"""
    if gw.recovery.todo:
        await asyncio.wait_for(gw.recovery.run(), 5)
    for _ in range(20):
        while not gw.inbox.empty():
            await gw.handle(gw.inbox.get_nowait())
        if gw.busy():
            await gw.main_task
            await asyncio.sleep(0)
        elif gw.inbox.empty():
            break
    await gw.memory.drain()


async def hear(gw, text):
    """用户说一句，走收件箱。"""
    gw.submit(Inbound("fake", text))
    await gw.handle(gw.inbox.get_nowait())
    await gw.main_task


class Snaps:
    """每写一次盘就拷一份目录：每一份都是“在这里被杀”之后磁盘上的样子。"""

    def __init__(self, monkeypatch, gw, src, out):
        self.ch, self.src, self.out, self.at = gw.channels["fake"], src, out, []
        self.on = False
        for cls, name in ((Session, "append"), (Db, "release"), (Db, "__exit__")):
            monkeypatch.setattr(cls, name, self._after(getattr(cls, name)))

    def _after(self, fn):
        def wrapped(obj, *a, **kw):
            result = fn(obj, *a, **kw)
            if self.on and not getattr(obj, "holding", False):
                self.take()
            return result
        return wrapped

    def take(self, mark=""):
        self.at.append(self.out / f"{len(self.at):03d}-{'replied' if self.ch.replies else mark}")
        freeze(self.src, self.at[-1])

    def run(self, coro):
        self.on = True
        try:
            return asyncio.run(coro)
        finally:
            self.on = False


def dangling(messages):
    """发起了、没有结果，或者结果给了两遍的工具调用：模型服务会直接报错。"""
    asked = [c["id"] for m in messages for c in m.get("tool_calls") or []]
    return sorted(asked) != sorted(m["tool_call_id"] for m in messages if m["role"] == "tool")


def card(ch, title="要接着做吗"):
    return next((c for c in reversed(ch.cards) if title in str(c)), None)


def press(gw, card_, action):
    button = next(b for e in card_["elements"] for b in e.get("actions", []) if b["value"].get("action") == action)
    return gw.on_card_action(button["value"], "fake")["text"]


# ---------------- 一次提交 ----------------
def test_what_a_tool_writes_is_saved_all_at_once_with_its_mark(tmp_path):
    gw, *_ = make_gateway(tmp_path, channels={"fake": Yes()}, script=[{"tool_calls": [call("c1", "two", n=1)]}, "好了"])
    db, seen = gw.memory.store.db, []
    other = MemoryStore(tmp_path / "memory.db", gw.clock).db            # 另一个连接：只看得到真的提交了的

    def two(n):
        for k in ("甲", "乙"):
            with db:
                db.execute("INSERT INTO kv(key, value) VALUES (?, '1')", (k,))
            seen.append(other.execute("SELECT COUNT(*) FROM kv WHERE key IN ('甲', '乙')").fetchone()[0])
        with pytest.raises(ValueError), db:                             # 里面一块出错，只退回那一块
            db.execute("INSERT INTO kv(key, value) VALUES ('丙', '1')")
            raise ValueError
        return "写了两条"
    gw.tools["two"] = Tool("two", "", params(["n"], n="integer"), two)
    marks = []
    gw.main_agent().on("event", lambda t, d: marks.extend(map(dict, other.execute("SELECT * FROM steps"))) if t == "tool_end" else None)
    asyncio.run(hear(gw, "写两条"))
    assert seen == [0, 0] and [r["key"] for r in other.execute("SELECT key FROM kv WHERE key IN ('甲', '乙', '丙')")] == ["乙", "甲"]
    assert [(m["tool"], m["done"], m["result"]) for m in marks] == [("two", 1, "写了两条")]
    assert db.execute("SELECT COUNT(*) FROM steps").fetchone()[0] == 0          # 一轮结束就清掉


def test_a_step_that_waits_is_saved_part_by_part(tmp_path):
    """中间要停下来等的工具：停之前写的先提交、记一笔“动过了”；别的任务趁机写的不算它的。"""
    gw, *_ = make_gateway(tmp_path, channels={"fake": Yes()}, script=[{"tool_calls": [call("c1", "slow")]}, "好了"])
    db, marks = gw.memory.store.db, []
    look = lambda: marks.append([(r["touched"], r["done"]) for r in db.execute("SELECT * FROM steps")])

    async def slow():
        await asyncio.sleep(0)                                          # 还什么都没写
        look()
        gw.memory.store.kv_set("甲", 1)
        await asyncio.sleep(0)
        look()
        return "好"
    gw.tools["slow"] = Tool("slow", "", params([]), slow)
    asyncio.run(hear(gw, "慢慢写"))
    assert marks == [[], [(1, 0)]] and gw.memory.store.kv_get("甲") == 1


def test_bookkeeping_does_not_count_as_changing_anything(tmp_path):
    gw, *_ = make_gateway(tmp_path, channels={"fake": Yes()}, script=[{"tool_calls": [call("c1", "ask")]}, "好了"])
    marks = []

    async def ask():
        gw.memory.store.cache_put("k", [0.1])                      # 记个缓存，再等别的
        await asyncio.sleep(0)
        marks.append(gw.memory.store.db.execute("SELECT COUNT(*) FROM steps").fetchone()[0])
        return "好"
    gw.tools["ask"] = Tool("ask", "", params([]), ask)
    asyncio.run(hear(gw, "问一下"))
    assert marks == [0]


def test_a_failing_tool_keeps_what_it_wrote_and_its_error(tmp_path):
    gw, llm, *_ = make_gateway(tmp_path, channels={"fake": Yes()}, script=[{"tool_calls": [call("c1", "bad")]}, "出错了"])

    def bad():
        gw.memory.store.kv_set("甲", 1)
        raise RuntimeError("写到一半")
    gw.tools["bad"] = Tool("bad", "", params([]), bad)
    asyncio.run(hear(gw, "试试"))
    assert gw.memory.store.kv_get("甲") == 1 and llm.seen[-1][-1]["content"] == "[ERROR] RuntimeError: 写到一半"
    gw.memory.store.kv_set("乙", 1)                                       # 连接还是好的
    assert not gw.memory.store.db.holding and not gw.memory.store.db.in_transaction


def test_files_are_not_touched_by_a_tool_that_says_it_only_writes_the_database(tmp_path):
    """conftest 盯着：没标 outside 的写工具动了文件就报错，不然重启后会以为它一点没做。"""
    gw, llm, *_ = make_gateway(tmp_path, channels={"fake": Yes()}, script=[{"tool_calls": [call("c1", "sly")]}, "好了"])

    def sly():
        (tmp_path / "x.txt").write_text("x", encoding="utf-8")
        return "写了"
    gw.tools["sly"] = Tool("sly", "", params([]), sly)
    asyncio.run(hear(gw, "写"))
    assert "outside" in llm.seen[-1][-1]["content"] and SLY == ["x.txt"]
    SLY.clear()


# ---------------- 对话：每个存盘点都断一次 ----------------
def bookkeeper(messages):
    """先查记忆，再记一笔账，再回答。只看对话做到哪了，所以断在哪都接得上。"""
    last = messages[-1]
    if last["role"] == "user":
        return {"tool_calls": [call("call_0", "memory_search", query="午饭")]}
    if "已记账" in last["content"]:
        return "记好了，35 元"
    return {"tool_calls": [call("call_0", "ledger_add", amount=35, note="午饭")]}       # 编号故意重复：有的模型服务就是这样


def entries(gw):
    return [(r["amount"], r["note"]) for r in gw.memory.store.db.execute("SELECT amount, note FROM ledger")]


def test_chat_is_finished_exactly_once_wherever_it_was_cut(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    gw, *_ = make_gateway(src, bookkeeper, channels={"fake": Yes()}, **QUIET)
    gw.main_agent()
    snaps = Snaps(monkeypatch, gw, src, tmp_path)
    snaps.run(hear(gw, "午饭 35，记一下"))
    assert entries(gw) == [(35.0, "午饭")] and len(snaps.at) > 12
    redone = []
    for home in snaps.at:
        gw, llm, _, ch = boot(home, bookkeeper)
        before = len(entries(gw))
        asyncio.run(settle(gw))
        assert entries(gw) == [(35.0, "午饭")], home.name                                 # 不多不少，正好一笔
        assert "记好了，35 元" in "".join([*ch.replies, *ch.sent]) or home.name.endswith("replied"), home.name
        assert not dangling(gw.main.session.messages()) and card(ch) is None, home.name      # 不用问用户
        assert [t["text"] for t in gw.main.session.user_turns()] == ["午饭 35，记一下"]
        assert gw.memory.store.kv_get(RUNNING) is None and gw.unfinished.left() is None
        redone.append((before, len(llm.seen)))
        gw, llm, _, ch = boot(home, bookkeeper)                                          # 再重启一次，没有剩下的
        assert gw.recovery.todo == []
    assert {b for b, _ in redone} == {0, 1} and {n for _, n in redone} == {3, 2, 1, 0}        # 做过的步骤不重来：越往后断，重新问模型的次数越少


def test_the_user_is_told_before_it_goes_on(tmp_path):
    (tmp_path / "a").mkdir()
    gw, *_ = make_gateway(tmp_path / "a", bookkeeper)
    gw.tools["ledger_add"].run = lambda **kw: freeze(tmp_path / "a", tmp_path / "b") and "x"
    asyncio.run(hear(gw, "午饭 35，记一下"))
    gw, llm, _, ch = boot(tmp_path / "b", bookkeeper)
    asyncio.run(settle(gw))
    assert "「午饭 35，记一下」还没做完，我接着做" in ch.sent[0] and "前面 1 步" in ch.sent[0]
    assert len(llm.seen) == 1 and "接着做" not in str(gw.main.session.messages())            # 日志里和没断过一样


# ---------------- 查不出做没做完的 ----------------
def cut_while_saving(tmp_path, script=(), **kw):
    """跑到 save（会动文件的写工具）中间被杀，返回拷下来的目录。"""
    src, out = tmp_path / "src", tmp_path / "cut"
    src.mkdir()
    gw, *_ = make_gateway(src, [{"tool_calls": [call("c1", "save", text="周报"), call("c2", "save", text="月报")]}, "存好了"],
                          channels={"fake": Yes()}, **QUIET)
    add_save(gw, lambda text: out.exists() or freeze(src, out))
    asyncio.run(hear(gw, "存一下周报和月报"))
    done = []
    gw, llm, clock, ch = boot(out, script, add=lambda gw: add_save(gw, done.append), **kw)
    return gw, llm, clock, ch, done


def add_save(gw, do):
    def save(text):
        do(text)
        return f"已保存 {text}"
    gw.tools["save"] = Tool("save", "", params(["text"], text="string"), save, describe=lambda a: f"保存一条：{a['text']}", outside=True)


def test_cut_while_changing_files_asks_and_never_repeats_it(tmp_path):
    gw, llm, clock, ch, done = cut_while_saving(tmp_path, ["周报已经在了，月报还没存"])
    asyncio.run(settle(gw))
    text = ch.sent[0]
    assert "「存一下周报和月报」没做完" in text and "断在这一步：保存一条：周报" in text and "只做了一半" in text and "/接着做" in text
    assert done == [] and llm.seen == [] and ch.replies == []
    assert "接着做" in press(gw, card(ch), "yes")
    assert "不用再点" in press(gw, card(ch), "yes")                                       # 手快点了两下
    asyncio.run(settle(gw))
    results = [m["content"] for m in llm.seen[0] if m["role"] == "tool"]
    assert "可能已经做了一部分" in results[0] and "没有执行" in results[1] or "强行结束" in results[0]   # 让模型先查清楚
    assert done == [] and ch.replies == ["周报已经在了，月报还没存"] and len(llm.seen) == 1
    assert "处理过了" in press(gw, card(ch), "yes")


def test_saying_no_drops_it_and_the_model_knows(tmp_path):
    gw, llm, _, ch, done = cut_while_saving(tmp_path, ["好的"])
    asyncio.run(settle(gw))
    assert "不做了" in press(gw, card(ch), "no")
    asyncio.run(hear(gw, "那算了"))
    assert "不接着做" in str(llm.seen[0]) and not dangling(llm.seen[0]) and done == []
    assert "没有做到一半的事" in asyncio.run(gw.command("/接着做")) and "用法" in asyncio.run(gw.command("/接着做 明天"))
    assert gw.memory.store.db.execute("SELECT COUNT(*) FROM steps").fetchone()[0] == 0


def test_question_is_dropped_after_a_day(tmp_path):
    gw, _, clock, ch, _ = cut_while_saving(tmp_path)
    asyncio.run(settle(gw))
    clock.advance(hours=24, seconds=1)
    assert "处理过了" in press(gw, card(ch), "yes")


def test_too_long_ago_asks_first(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    gw, *_ = make_gateway(src, [{"tool_calls": [call("c1", "look")]}, "看完了"], **QUIET)
    look = lambda gw, do=lambda: None: gw.tools.update(look=Tool("look", "", params([]), lambda: do() or "看过了", read_only=True))
    look(gw, lambda: [freeze(src, tmp_path / n) for n in "ab"] and None)
    asyncio.run(hear(gw, "看一眼"))
    gw, _, _, ch = boot(tmp_path / "a", ["看完了"], later=timedelta(seconds=FRESH - 5), add=look)
    asyncio.run(settle(gw))
    assert ch.replies == ["看完了"] and not ch.cards
    gw, llm, _, ch = boot(tmp_path / "b", ["看完了"], later=timedelta(seconds=FRESH + 5), add=look)
    asyncio.run(settle(gw))
    assert "隔得有点久" in ch.sent[0] and llm.seen == []
    gw.submit(Inbound("fake", "/接着做"))
    asyncio.run(settle(gw))
    assert ch.replies[0] == "好，接着做：「看一眼」"
    assert ch.replies[-1] == "看完了" and [m["content"] for m in llm.seen[0] if m["role"] == "tool"] == ["看过了"]


def test_long_task_counts_from_when_it_died_not_from_when_it_started(tmp_path):
    """一步就跑了两小时的任务，刚断的：靠“还活着”的记录，不会被当成两小时前的事。"""
    gw, _, _, clock, _ = make_gateway(tmp_path, [], **QUIET)
    s = gw.main_agent().session
    s.add_message({"role": "user", "content": "慢慢查"}, raw="慢慢查")
    gw.unfinished.started(0, "fake", tries=0, approved=0)
    clock.advance(hours=2)

    async def main():
        gw.main_task = asyncio.create_task(asyncio.sleep(3600))
        real, naps = asyncio.sleep, []

        async def nap(s):
            naps.append(s)
            if len(naps) > 1:
                raise asyncio.CancelledError
        asyncio.sleep = nap
        try:
            await gw.unfinished.beat()
        except asyncio.CancelledError:
            pass
        finally:
            asyncio.sleep = real
            gw.main_task.cancel()
    asyncio.run(main())
    gw, _, _, ch = boot(tmp_path, ["查完了"], later=timedelta(hours=2, minutes=5))
    asyncio.run(settle(gw))
    assert ch.replies == ["查完了"]


def test_a_task_that_keeps_killing_the_gateway_is_not_continued_forever(tmp_path):
    home = tmp_path / "0"
    home.mkdir()

    def add(gw, n=[0]):
        def bomb():
            n[0] += 1
            freeze(home, tmp_path / str(n[0]))
            return "x"
        gw.tools["bomb"] = Tool("bomb", "", params([]), bomb, read_only=True)
    model = lambda m: {"tool_calls": [call("c1", "bomb")]} if m[-1]["role"] == "user" else "好了"
    gw, *_ = make_gateway(home, model, **QUIET)
    add(gw)
    asyncio.run(hear(gw, "试试"))
    for n in range(1, MAX_TRIES + 1):
        home = tmp_path / str(n)
        gw, _, _, ch = boot(home, model, add=add)
        asyncio.run(settle(gw))
        assert not ch.cards and "我接着做" in ch.sent[0]
    home = tmp_path / str(MAX_TRIES + 1)
    gw, llm, _, ch = boot(home, model, add=add)
    asyncio.run(settle(gw))
    assert f"接着做了 {MAX_TRIES} 次" in ch.sent[0] and llm.seen == []


def test_long_message_is_cut_with_dots(tmp_path):
    gw, *_ = make_gateway(tmp_path, [], **QUIET)
    text = "把这个工作区里的统计脚本修好" * 6
    gw.unfinished.started(len(gw.main_agent().session.events), "fake", tries=0, approved=0)
    gw.main.session.add_message({"role": "user", "content": text}, raw=text)
    gw, _, _, ch = boot(tmp_path, ["修好了"])
    asyncio.run(settle(gw))
    assert f"「{text[:60]}……」还没做完" in ch.sent[0] and ch.replies == ["修好了"]


def test_network_still_down_after_a_reboot_keeps_the_task(tmp_path):
    (tmp_path / "src").mkdir()
    gw, *_ = make_gateway(tmp_path / "src", bookkeeper)
    gw.tools["ledger_add"].run = lambda **kw: freeze(tmp_path / "src", tmp_path / "cut") or "x"
    asyncio.run(hear(gw, "午饭 35，记一下"))
    down = [1]

    def model(messages):
        if messages[-1]["role"] == "tool" and "已记账" in messages[-1]["content"] and down:
            raise ConnectionError("还没连上网")
        return bookkeeper(messages)
    gw, llm, _, ch = boot(tmp_path / "cut", model)
    asyncio.run(settle(gw))
    assert "还没连上网" in ch.replies[0] and "发 /接着做" in ch.replies[0] and entries(gw) == [(35.0, "午饭")]
    down.clear()
    gw.submit(Inbound("fake", "/接着做"))
    asyncio.run(settle(gw))
    assert ch.replies[-1] == "记好了，35 元" and entries(gw) == [(35.0, "午饭")] and not dangling(gw.main.session.messages())
    assert gw.unfinished.left() is None and len(gw.main.session.user_turns()) == 1


# ---------------- 对话已经往下走了 ----------------
def test_said_something_else_first_then_asks_to_go_on(tmp_path):
    gw, llm, _, ch, done = cut_while_saving(tmp_path, ["晴天", {"tool_calls": [call("r1", "task_resume")]}, "好，接着做", "查过了，都存好了"])
    asyncio.run(settle(gw))
    asyncio.run(hear(gw, "今天天气怎么样"))
    assert not dangling(llm.seen[0]) and "晴天" == ch.replies[-1]
    asyncio.run(hear(gw, "接着做刚才那个"))
    asyncio.run(settle(gw))
    assert ch.replies[-1] == "查过了，都存好了" and done == []
    said = llm.seen[-1][-1]
    assert said["role"] == "user" and "<resume>" in said["content"] and "「存一下周报和月报」" in said["content"] and "保存一条：周报" in said["content"]
    assert [t["text"] for t in gw.main.session.user_turns()] == ["存一下周报和月报", "今天天气怎么样", "接着做刚才那个"]
    assert gw.unfinished.left() is None


def test_model_cannot_decide_to_go_on_by_itself(tmp_path):
    gw, llm, _, ch, _ = cut_while_saving(tmp_path, [{"tool_calls": [call("r1", "task_resume")]}, "要接着做吗？",
                                                    {"tool_calls": [call("r2", "task_resume", yes=False)]}, "好，不做了"])
    asyncio.run(settle(gw))
    asyncio.run(hear(gw, "今天天气怎么样"))
    assert "先问他" in [m["content"] for m in llm.seen[1] if m["role"] == "tool"][-1] and gw.unfinished.left()["asked"]
    asyncio.run(hear(gw, "算了，不用做了"))
    assert gw.unfinished.left() is None


def test_next_day_it_goes_on_in_a_new_session(tmp_path):
    gw, llm, clock, ch, _ = cut_while_saving(tmp_path, ["查过了"])
    asyncio.run(settle(gw))
    old = gw.main.session.path
    clock.advance(hours=20)
    press(gw, card(ch), "yes")
    asyncio.run(settle(gw))
    assert gw.main.session.path != old and "上一段对话里的事" in llm.seen[-1][-1]["content"] and ch.replies == ["查过了"]


def test_reply_goes_to_the_other_side_when_the_window_is_gone(tmp_path):
    src = tmp_path / "src"
    src.mkdir()
    gw, *_ = make_gateway(src, [{"tool_calls": [call("c1", "look")]}, "看完了"], channels={"local:1": Yes("local:1")}, **QUIET)
    look = lambda gw, do=lambda: None: gw.tools.update(look=Tool("look", "", params([]), lambda: do() or "看过了", read_only=True))
    look(gw, lambda: freeze(src, tmp_path / "cut") and None)

    async def main():
        gw.submit(Inbound("local:1", "看一眼"))
        await gw.handle(gw.inbox.get_nowait())
        await gw.main_task
    asyncio.run(main())
    phone = FakeChannel("phone", remote=True)
    gw, *_ = make_gateway(tmp_path / "cut", ["看完了"], channels={"phone": phone}, start=START, **QUIET)
    look(gw)
    gw.recovery.wait = 0.0
    gw.recovery.start()
    asyncio.run(settle(gw))
    assert "我接着做" in phone.sent[0] and phone.replies == ["看完了"]


# ---------------- 卡片、批准过的那一步 ----------------
def test_cards_waiting_for_the_reply_are_not_lost(tmp_path):
    src, cut = tmp_path / "src", tmp_path / "cut"
    src.mkdir()

    def add(gw, do=lambda: None):
        async def draft():
            await gw._emit_card(gw.channels["fake"], {"elements": [{"text": "草稿卡片"}]}, "草稿卡片")
            return "拟好了"
        gw.tools["draft"] = Tool("draft", "", params([]), draft)
        gw.tools["look"] = Tool("look", "", params([]), lambda: do() or "看过了", read_only=True)
    script = [{"tool_calls": [call("c1", "draft"), call("c2", "look")]}, "拟好了，看看卡片"]
    gw, _, _, _, chans = make_gateway(src, script, channels={"fake": Yes()}, **QUIET)
    add(gw, lambda: freeze(src, cut) and None)
    asyncio.run(hear(gw, "拟一份"))
    rows = lambda gw: gw.memory.store.db.execute("SELECT COUNT(*) FROM card_queue").fetchone()[0]
    assert len(chans["fake"].cards) == 1 and rows(gw) == 0
    gw, _, _, ch = boot(cut, ["拟好了，看看卡片"], add=add)
    assert rows(gw) == 1
    asyncio.run(settle(gw))
    assert len(ch.cards) == 1 and ch.replies == ["拟好了，看看卡片"] and rows(gw) == 0          # 还是跟在回复后面，只发一次


def test_a_step_approved_afterwards_is_not_lost_or_done_twice(tmp_path, monkeypatch):
    """过了一会儿才点的允许，执行前后每个存盘点都断一次。"""
    src = tmp_path / "src"
    src.mkdir()

    class Away(FakeChannel):
        async def ask_approval(self, req):
            await asyncio.sleep(3600)

    def add(gw):
        def keep(text):
            with gw.memory.store.db as db:
                db.execute("INSERT INTO ledger(ts, amount, category, note, created_at) VALUES (0, 1, '其他', ?, 0)", (text,))
            return "记下了"
        gw.tools["keep"] = Tool("keep", "", params(["text"], text="string"),
                                keep)
    model = lambda m: ({"tool_calls": [call("c1", "keep", text="甲")]} if m[-1]["role"] == "user" and "<approved>" not in m[-1]["content"] else
                       "等你批准" if "等用户批准" in m[-1]["content"] else "办好了")
    gw, _, _, _, chans = make_gateway(src, model, channels={"fake": Away()}, approval_timeout=0.01, **QUIET)
    add(gw)
    asyncio.run(hear(gw, "记一条"))
    value = next(b["value"] for b in chans["fake"].cards[-1]["elements"][-1]["actions"] if b["value"]["choice"] == "once")
    chans["fake"].replies.clear()
    snaps = Snaps(monkeypatch, gw, src, tmp_path)

    async def approve():
        gw.on_card_action(value, "fake")
        await gw.handle(gw.inbox.get_nowait())
        await gw.main_task
    snaps.run(approve())
    assert entries(gw) == [(1.0, "甲")]
    for home in snaps.at:
        gw, _, _, ch = boot(home, model, add=add, channels={"fake": Away()}, approval_timeout=0.01)
        asyncio.run(settle(gw))
        assert entries(gw) == [(1.0, "甲")], home.name
        assert "办好了" in "".join([*ch.replies, *ch.sent]) or home.name.endswith("replied"), home.name
        assert not card(ch), home.name
        assert not dangling(gw.main.session.messages()) and gw.approvals.get(1)["state"] == "done", home.name


def test_an_approved_step_cut_half_way_asks_before_anything_else(tmp_path):
    src, cut = tmp_path / "src", tmp_path / "cut"
    src.mkdir()
    script = [{"tool_calls": [call("c1", "save", text="周报")]}, "等你批准", "存好了"]
    gw, _, _, _, chans = make_gateway(src, script, channels={"fake": FakeChannel()}, approval_timeout=0.01, **QUIET)
    chans["fake"].ask_approval = lambda req: asyncio.sleep(3600)
    add_save(gw, lambda text: freeze(src, cut))
    asyncio.run(hear(gw, "存一下周报"))
    gw.on_card_action(next(b["value"] for b in chans["fake"].cards[-1]["elements"][-1]["actions"] if b["value"]["choice"] == "once"), "fake")
    asyncio.run(settle(gw))
    done = []
    gw, _, _, ch = boot(cut, ["看了，已经存好了"], add=lambda gw: add_save(gw, done.append))
    asyncio.run(settle(gw))
    assert "刚才那件事没做完" in ch.sent[0] and "保存一条：周报" in ch.sent[0] and gw.approvals.get(1)["state"] == "done"
    press(gw, card(ch), "yes")
    asyncio.run(settle(gw))
    assert done == [] and ch.replies == ["看了，已经存好了"]                                   # 批准只管一次，不会照着再做一遍


# ---------------- 编码 ----------------
def coding_model(messages):
    """主对话把活交给 coder；coder 先读、再写、再跑命令、再汇报。只看各自的对话做到哪了。"""
    last = messages[-1]
    if "coding agent" not in messages[0]["content"]:
        if last["role"] == "tool":
            return "改好了：" + last["content"].split("改动的文件：")[-1].split("。")[0] if coding_model.where == "pc" else "派出去了"
        return {"tool_calls": [call("call_0", "delegate_coding", task="给计数器加一", workspace=str(coding_model.ws), where=coding_model.where)]}
    again = (NOT_STARTED, INTERRUPTED) if coding_model.where == "sandbox" else (NOT_STARTED,)          # 断在一半的：副本里写同样的内容，再写一遍没关系
    done = [m["tool_calls"][0]["function"]["name"] for m, got in zip(messages, messages[1:]) if m.get("tool_calls") and not got["content"].startswith(again)]
    for step in (call("call_0", "read_file", path="n.txt"), call("call_0", "write_file", path="n.txt", content="1"), call("call_0", "shell", command="echo ok")):
        if step["function"]["name"] not in done:
            return {"tool_calls": [step]}
    return "n.txt 改成了 1"


coding_model.where = "pc"               # 直接在电脑上跑的；沙箱里的那条测试自己改
ON_PC = "不用沙箱，给计数器加一"


def test_coding_goes_on_from_where_it_was_cut(tmp_path, monkeypatch):
    src, ws = tmp_path / "src", tmp_path / "src" / "ws"
    ws.mkdir(parents=True)
    (ws / "n.txt").write_text("0", encoding="utf-8")
    coding_model.ws = ws
    from myagent import tools
    steps = []
    real = tools.make_tools

    def watched(root, hide=()):
        out = real(root, hide)
        for name in ("write_file", "shell"):
            run = out[name].run

            def spy(name=name, run=run, **args):
                steps.append(name)
                if snaps.on:
                    snaps.take("doing")                          # 正做着的时候也断一次
                return run(**args)
            out[name].run = spy
        return out
    monkeypatch.setattr("myagent.extensions.coding.direct.make_tools", watched)
    kw = {"ext": {"PA_WORKSPACES": str(ws)}}
    gw, *_ = make_gateway(src, coding_model, channels={"fake": Yes()}, **QUIET, **kw)
    gw.main_agent()
    snaps = Snaps(monkeypatch, gw, src, tmp_path)
    snaps.run(hear(gw, ON_PC))
    assert gw.channels["fake"].replies == ["改好了：n.txt"] and steps == ["write_file", "shell"]
    asked = set()
    for home in snaps.at:
        coding_model.ws = home / "ws"
        steps.clear()
        logs = {p: p.read_bytes() for p in home.glob("home/subagents/*.jsonl")}
        gw, llm, _, ch = boot(home, coding_model, ext={"PA_WORKSPACES": str(home / "ws")})
        # 日志里记着的工作区是原来那个目录，副本换了地方：把两边都放行，免得测成“不在允许的工作区里”
        gw.ext.loaded["coding"].setting = lambda key, _get=gw.ext.loaded["coding"].setting: f"{ws};{home / 'ws'}" if key == "PA_WORKSPACES" else _get(key)
        asyncio.run(settle(gw))
        for row in gw.approvals.waiting():                       # 断在等用户点头的那一刻：点了才接着做
            assert steps == [] and "停在等你批准的那一步" in ch.sent[0], home.name
            gw.recovery.answer(row["id"], True, "fake")
            asyncio.run(settle(gw))
        if c := card(ch):
            asked.add(home.name.split("-")[-1])
            assert steps == [] and ("写文件 n.txt" in str(c) or "跑命令 echo ok" in str(c)), home.name       # 问之前什么都不做
            press(gw, c, "yes")
            asyncio.run(settle(gw))
            assert "只做了一半，先看看现在是什么状态" in str(llm.seen), home.name
        assert "改好了：" in "".join([*ch.replies, *ch.sent]) or home.name.endswith("replied"), home.name
        assert len(steps) == len(set(steps)), home.name                                                # 做过的不重做
        assert not dangling(gw.main.session.messages()), home.name
        (log,) = home.glob("home/subagents/*.jsonl")                                                   # 一直是同一份日志
        assert not dangling(Session(log).messages()) and all(log.read_bytes().startswith(b) for b in logs.values()), home.name
        assert not logs or "delegate_coding" not in [r.tool for r in ch.asked], home.name                # 开工前批准过的，不再问一遍
    assert asked and len(snaps.at) > 25


def test_coder_is_told_what_changed_while_it_was_away(tmp_path, monkeypatch):
    src, ws = tmp_path / "src", tmp_path / "ws"
    src.mkdir()
    ws.mkdir()
    coding_model.ws = ws
    (ws / "n.txt").write_text("0", encoding="utf-8")
    (ws / "old.txt").write_text("老文件", encoding="utf-8")
    os.utime(ws / "old.txt", (0, 0))
    kw = {"ext": {"PA_WORKSPACES": str(ws)}}
    gw, llm, *_ = make_gateway(src, lambda m: (freeze(src, tmp_path / "cut") if len(llm.seen) == 3 else None) or coding_model(m), channels={"fake": Yes()}, **QUIET, **kw)
    asyncio.run(hear(gw, ON_PC))
    (ws / "n.txt").write_text("用户自己改成了 5", encoding="utf-8")
    gw, llm, _, ch = boot(tmp_path / "cut", coding_model, **kw)
    asyncio.run(settle(gw))
    told = next(m["content"] for m in llm.seen[0] if "<restarted>" in str(m.get("content")))
    assert "n.txt" in told and "old.txt" not in told and "只做了一半" not in told and not ch.cards


def test_talked_about_something_else_then_the_coder_goes_on_with_its_own_log(tmp_path):
    src, ws = tmp_path / "src", tmp_path / "ws"
    src.mkdir()
    ws.mkdir()
    coding_model.ws = ws
    (ws / "n.txt").write_text("0", encoding="utf-8")
    kw = {"ext": {"PA_WORKSPACES": str(ws)}}
    gw, llm, *_ = make_gateway(src, lambda m: (freeze(src, tmp_path / "cut") if len(llm.seen) == 3 else None) or coding_model(m), channels={"fake": Yes()}, **QUIET, **kw)
    asyncio.run(hear(gw, ON_PC))
    model = lambda m: "晴" if "天气" in str(m[-1]["content"]) else coding_model(m)
    gw, llm, _, ch = boot(tmp_path / "cut", model, later=timedelta(hours=2), **kw)
    asyncio.run(settle(gw))
    asyncio.run(hear(gw, "今天天气怎么样"))
    assert ch.replies == ["晴"] and "隔得有点久" in ch.sent[0]
    press(gw, card(ch), "yes")
    asyncio.run(settle(gw))
    assert ch.replies[-1] == "改好了：n.txt" and not dangling(gw.main.session.messages())
    (log,) = (tmp_path / "cut").glob("home/subagents/*.jsonl")
    assert sum("<task>" in str(m.get("content")) for m in Session(log).messages()) == 1           # 接着原来那份日志，没有另起一个
    assert [r.tool for r in ch.asked] == ["shell"]                                              # 派活那一步用户批准过、也点了接着做，不再问；跑命令照问


def test_coding_in_the_sandbox_goes_on_without_asking(tmp_path, monkeypatch):
    """在后台的沙箱里做的，断在哪一步都直接接着做，不用先问：原项目没有动过。同一次派活只有一件，做完的卡片一定送到，要合照样得用户点头。"""
    src, ws = tmp_path / "src", tmp_path / "src" / "ws"
    ws.mkdir(parents=True)
    (ws / "n.txt").write_text("0", encoding="utf-8")
    coding_model.ws, coding_model.where = ws, "sandbox"
    counts = []

    async def whole(gw):
        await hear(gw, "给计数器加一")
        await coded(gw)

    async def again(gw):                    # 真的网关起来时就是这个次序：先接上重启前的，再叫醒后台的活
        coding(gw).startup()
        await settle(gw)
        await coded(gw)
    try:
        gw, *_ = make_gateway(src, coding_model, channels={"fake": Yes()}, **QUIET, ext={"PA_WORKSPACES": str(ws)})
        gw.main_agent()
        snaps = Snaps(monkeypatch, gw, src, tmp_path)
        snaps.run(whole(gw))
        assert gw.channels["fake"].replies == ["派出去了"] and (ws / "n.txt").read_text(encoding="utf-8") == "0"
        for home in snaps.at:
            coding_model.ws = home / "ws"
            gw, llm, _, ch = boot(home, coding_model, ext={"PA_WORKSPACES": str(home / "ws")})
            gw.ext.loaded["coding"].setting = lambda key, _get=gw.ext.loaded["coding"].setting: f"{ws};{home / 'ws'}" if key == "PA_WORKSPACES" else _get(key)
            jobs, db = coding(gw).jobs, gw.memory.store.db
            sent = bool(jobs.list("ready")) and not db.execute("SELECT 1 FROM card_queue").fetchone()       # 断之前卡片已经发出去了
            asyncio.run(again(gw))
            for row in gw.approvals.waiting():
                gw.recovery.answer(row["id"], True, "fake")
                asyncio.run(again(gw))
            assert not [c for c in ch.cards if "接着做" in str(c)], home.name
            assert (home / "ws" / "n.txt").read_text(encoding="utf-8") == "0", home.name
            assert sent or len([c for c in ch.cards if "编码结果（编号 1）" in str(c)]) == 1, home.name
            with db:                                                 # 副本换了地方：账本里记的是原来的路径
                db.execute("UPDATE coding_jobs SET workspace = ?", (str(home / "ws"),))
            (job,) = jobs.list(*STATES)
            assert job["state"] == "ready" and [f["path"] for f in job["result"]["files"]] == ["n.txt"], home.name
            assert len(list(home.glob("home/subagents/*.jsonl"))) == 1 and not db.execute("SELECT 1 FROM steps").fetchone(), home.name
            assert "没有提交 git" in asyncio.run(coding(gw).merge(job)) and (home / "ws" / "n.txt").read_text(encoding="utf-8") == "1", home.name
            counts.append(len([m for m in llm.seen if "coding agent" in m[0]["content"]]))
        assert len(snaps.at) > 25 and set(counts) >= {0, 1, 2, 3, 4} and max(counts) == 4            # 越往后断，重新问的越少，从来没有多问
    finally:
        coding_model.where = "pc"


# ---------------- 排行程 ----------------
def test_trip_is_not_looked_up_again(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    train = {"code": "G1", "from": "北京南", "to": "上海虹桥", "depart": "06:30", "arrive": "11:24", "duration": "04:54", "seats": {"二等座": "有"}, "price": {"二等座": 795.0}}
    trains = {("北京", "上海", "2026-12-20"): [train]}
    model = lambda m: {"tool_calls": [call("call_0", "travel_plan", request="12-20 从北京去上海 3 天 参加会议")]} if m[-1]["role"] == "user" else "排好了，看看卡片"

    def travel(messages):                    # 先多查一次车次，再给一份 JSON 坏了的，再修好
        done = [m for m in messages if m["role"] == "assistant"]
        return ({"tool_calls": [call("call_0", "train_search", from_city="北京", to_city="上海", date="2026-12-20")]} if not done else
                "这不是 JSON" if len(done) == 1 else plan_for(messages))

    def kw():
        return {"travel_llm": FakeLLM(script=travel), "travel_sources": OfflineSources(trains=trains)}
    opts = kw()
    gw, *_ = make_gateway(src, model, channels={"fake": Yes()}, **QUIET, **opts)
    gw.main_agent()
    snaps = Snaps(monkeypatch, gw, src, tmp_path)
    snaps.run(hear(gw, "12-20 去上海开会，帮我排一下"))
    whole = len(opts["travel_llm"].seen)
    assert whole == 3 and len(opts["travel_sources"].calls) == 2 or opts["travel_sources"].calls
    pending = lambda gw: [json.loads(r["value"]) for r in gw.memory.store.db.execute("SELECT value FROM kv WHERE key LIKE 'trip_preview:%'")]
    assert len(pending(gw)) == 1
    counts = []
    for home in snaps.at:
        opts = kw()
        data = list(home.glob("home/trips/*.data.json"))
        gw, _, _, ch = boot(home, model, **opts)
        asyncio.run(settle(gw))
        assert [p["status"] for p in pending(gw)] == ["pending"], home.name                      # 正好一份预览
        assert not card(ch) and ("排好了" in "".join([*ch.replies, *ch.sent]) or home.name.split("-")[-1] == "replied"), home.name
        assert len(list(home.glob("home/trips/*.jsonl"))) == 1, home.name
        for log in home.glob("home/trips/*.jsonl"):
            assert not dangling(Session(log).messages()), home.name
        if data:
            assert len(opts["travel_sources"].calls) <= 1, home.name                             # 开头那批数据不重新查
        counts.append(len(opts["travel_llm"].seen))
        assert any("上海" in str(c) and "确认" in str(c) for c in ch.cards) or home.name.endswith("replied"), home.name
    assert set(counts) == set(range(whole + 1))                                                 # 越往后断，重新问的次数越少


def test_changing_a_trip_goes_on_too(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    opts = {"travel_llm": FakeLLM(script=plan_for), "travel_sources": OfflineSources()}
    gw, *_ = make_gateway(src, [], channels={"fake": Yes()}, start=datetime(2026, 12, 7, 10, 0), **QUIET, **opts)
    asyncio.run(gw.command("/trip 12-20 从北京去上海 3 天 参加会议"))
    asyncio.run(gw.command("/trip confirm " + gw.memory.store.db.execute("SELECT key FROM kv WHERE key LIKE 'trip_preview:%'").fetchone()[0].split(":")[1]))
    (trip,) = active_trips(gw.memory.store)
    model = lambda m: {"tool_calls": [call("call_0", "travel_revise", trip_id=trip["id"], feedback="改成 2 天")]} if m[-1]["role"] == "user" else "改好了"
    gw.llm.script = model
    snaps = Snaps(monkeypatch, gw, src, tmp_path)
    snaps.run(hear(gw, "去上海改成两天"))
    for home in snaps.at:
        opts = {"travel_llm": FakeLLM(script=plan_for), "travel_sources": OfflineSources()}
        gw, _, _, ch = boot(home, model, later=datetime(2026, 12, 7, 10, 0) - START, **opts)
        asyncio.run(settle(gw))
        rows = [json.loads(r["value"]) for r in gw.memory.store.db.execute("SELECT value FROM kv WHERE key LIKE 'trip_preview:%'")]
        assert [r["params"]["days"] for r in rows if r["status"] == "pending"] == [2], home.name
        assert not card(ch) and ("改好了" in "".join([*ch.replies, *ch.sent]) or home.name.endswith("replied")), home.name
        said = [m["content"] for m in Session(next(home.glob("home/trips/*.jsonl"))).messages() if m["role"] == "user"]
        assert sum("改成 2 天" in x for x in said) == 1, home.name                                 # 同一条修改意见只说一遍


# ---------------- 正常停下 ----------------
def test_orderly_restart_goes_on_like_a_crash(tmp_path):
    """orbit stop、设置里点重启：不当成“用户不想做了”。"""
    def add(gw, wait=False):
        gw.started = asyncio.Event()

        async def look():
            gw.started.set()
            await asyncio.sleep(3600 if wait else 0)
            return "看过了"
        gw.tools["look"] = Tool("look", "", params([]), look, read_only=True)
    gw, _, _, _, chans = make_gateway(tmp_path, [{"tool_calls": [call("c1", "look")]}], channels={"fake": Yes()}, **QUIET)

    async def main():
        add(gw, wait=True)
        gw.recovery.wait = 0.0
        gw.scheduler.run_forever = lambda interval=30: asyncio.sleep(3600)
        task = asyncio.create_task(gw.run_forever())
        await asyncio.sleep(0)
        gw.submit(Inbound("fake", "看一眼"))
        await asyncio.wait_for(gw.started.wait(), 5)
        gw.shutdown()
        await asyncio.wait_for(task, 10)
    asyncio.run(main())
    assert chans["fake"].replies == [] and gw.main.session.open_calls
    gw, llm, _, ch = boot(tmp_path, ["看完了"], add=add)
    asyncio.run(settle(gw))
    assert ch.replies == ["看完了"] and "用户中断" not in str(llm.seen[0])


def test_user_stop_is_final(tmp_path):
    gw, _, _, _, chans = make_gateway(tmp_path, [{"tool_calls": [call("c1", "look")]}], channels={"fake": Yes()}, **QUIET)

    async def main():
        started = asyncio.Event()

        async def look():
            started.set()
            await asyncio.sleep(3600)
        gw.tools["look"] = Tool("look", "", params([]), look, read_only=True)
        gw.submit(Inbound("fake", "看一眼"))
        await gw.handle(gw.inbox.get_nowait())
        await started.wait()
        gw.stop_run()
        await asyncio.wait([gw.main_task])
    asyncio.run(main())
    gw, *_ = boot(tmp_path)
    assert gw.recovery.todo == [] and gw.unfinished.left() is None


def test_broken_records_do_not_keep_the_gateway_from_starting(tmp_path):
    gw, *_ = make_gateway(tmp_path, [], **QUIET)
    gw.main_agent()
    gw.memory.store.kv_set(RUNNING, {"at": "坏的"})
    gw, _, _, ch = boot(tmp_path, ["在的"], channels={"fake": Yes(remote=True)})
    asyncio.run(settle(gw))
    assert "没能接上" in ch.sent[0] and gw.memory.store.kv_get(UNFINISHED) is None
    asyncio.run(hear(gw, "在吗"))
    assert ch.replies == ["在的"]
