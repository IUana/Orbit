"""连带检查（D100 第 2 步）：改了主意，把还照着旧想法在跑的几处找出来，点头才改，改完能放回去。"""
import asyncio
import json
from datetime import date, datetime

import pytest

from helpers import Router, call, make_gateway, plan_candidates
from myagent.extensions.feed.focus import BRIEF_KV, brief
from myagent.personal import focus, follow, places, rules
from myagent.personal.channels import Inbound
from myagent.personal.goals import live_goals, parse_deadline
from myagent.personal.ptools import make_note_tools
from myagent.personal.scheduler import Job
from myagent.personal.tasks import create_task
from myagent.session import Session
from myagent.tools import ToolError

START = datetime(2026, 12, 29, 10, 0)
SAID = "Redis 先放一放吧，这两周主要复习操作系统"


def world(tmp_path, *, script=("好。",), **scripts):
    """一个正在学 Redis 的人：每日任务、学习路径、画像一行、一条照发的提醒、一个不相干的目标。"""
    learn = tmp_path / "learn"
    notes = learn / "agent-notes"
    notes.mkdir(parents=True, exist_ok=True)
    gw, llm, memory, clock, chans = make_gateway(tmp_path, list(script), Router(**scripts), start=START, notes_roots=[learn], notes_write_dir=notes)
    store = memory.store
    store.set_block("study_profile", "正在学 Redis，每天一节（2026-12-20）\n喜欢先看例子再看定义", actor="user")
    gw.reminders.add(Job(name="Redis 每日提醒", prompt="看看今天该学 Redis 的哪一节，照 redis-plan.md 来", kind="daily", at="21:00", id="j1"))
    gw.reminders.add(Job(name="带身份证", prompt="带身份证", kind="daily", at="08:00", handler="reminder", id="j2"))
    return gw, llm, store, clock, chans["fake"]


def add_path(store, clock):
    with store.db:
        for i, title in enumerate(("持久化", "主从复制")):
            store.db.execute("INSERT INTO spots(id, title, path, level, half_life_days, importance, created_at) VALUES(?,?,NULL,0,1.0,1.0,?)", (f"s{i}", title, clock.time()))
    return create_task(store, clock, kind="path", goal="Redis 入门", space="study", steps=["s0", "s1"], status="active")["id"]


def add_goal(store, clock, title="期末考试", day="2027-01-10"):
    return create_task(store, clock, kind="goal", goal=title, space="study", deadline=parse_deadline(day, clock), constraints={"template": "learning"}, status="active")["id"]


def judged(*wants):
    """假模型：按名字里的词认出是第几处，回它该回的。wants：(词, 回答)。没点到的都是 keep。"""
    def answer(messages):
        shown = messages[1]["content"].split("<places>")[1]
        rows = [block for block in shown.split("\n\n") if block.strip().startswith("[")]
        out = []
        for i, block in enumerate(rows):
            got = next((w for word, w in wants if word in block), {"do": "keep"})
            out.append({"i": i, "why": "", **got})
        return {"places": out}
    return answer


DROP = {"do": "drop", "why": "专为 Redis 定的"}
CHANGED = {"facts": [], "asks": [], "mentioned": [], "changed": [{"quote": "Redis 先放一放吧", "what": "从每天学 Redis 变成先放着"}]}


async def chat(gw, text):
    await gw.handle(Inbound("fake", text))
    await settle(gw)


async def settle(gw):
    """等这一轮和后台记忆任务做完、卡片送出去。不等 gw.background 清空：没有窗口时，卡片会一直等着有人连上来。"""
    for _ in range(200):
        await asyncio.sleep(0)
        await gw.memory.drain()
        if not gw.busy() and not gw.recovery.todo:
            break
    for _ in range(5):
        await asyncio.sleep(0)


def say(gw, text):
    asyncio.run(chat(gw, text))


def click(gw, action, change=1, **kw):
    async def go():
        got = await gw.on_card_action({"kind": "follow", "action": action, "change": change, **kw}, channel="fake")
        await settle(gw)
        return got["text"]
    return asyncio.run(go())


def states(store, n=1):
    return [x["state"] for x in follow._get(store, n)["places"]]


# ---------------- 从一句话到一张卡片 ----------------
def test_a_change_of_mind_finds_every_place_and_nothing_moves_before_the_click(tmp_path):
    gw, llm, store, clock, ch = world(tmp_path, extract=[CHANGED], follow=[judged(("Redis 每日提醒", DROP), ("Redis 入门", DROP),
                                      ("正在学 Redis", {"do": "edit", "edits": [{"old": "正在学 Redis，每天一节", "new": "Redis 先放着"}]}))])
    pid = add_path(store, clock)
    say(gw, SAID)
    title, body = ch.cards[-1]["header"]["title"]["content"], str(ch.cards[-1])
    assert title == "你说“Redis 先放一放吧”，这几处还是旧的"
    assert "定时任务「Redis 每日提醒」**停掉" in body and "学习路径「Redis 入门」**暂停" in body and "「正在学 Redis，每天一节」→「Redis 先放着」" in body
    assert "带身份证" not in body            # 不相干的不出现
    assert "j1" in gw.scheduler.jobs and "正在学 Redis" in store.block("study_profile")["value"]                 # 点头之前什么都没动

    assert "处理过" not in click(gw, "all")
    assert "j1" not in gw.scheduler.jobs and "j2" in gw.scheduler.jobs
    assert store.db.execute("SELECT status FROM tasks WHERE id = ?", (pid,)).fetchone()[0] == "paused"
    assert store.block("study_profile")["value"].splitlines()[0] == "Redis 先放着（2026-12-20）"
    assert ch.cards[-1]["header"]["title"]["content"] == "改好了"
    assert "处理过" in click(gw, "all")                                                                      # 点两次不会做两遍

    assert follow.title(follow._get(store, 1)) == "你说“Redis 先放一放吧”"                                   # 改完了就不再说“还是旧的”

    assert "放回去了" in click(gw, "back")
    assert gw.scheduler.jobs["j1"].prompt.startswith("看看今天该学 Redis") and "正在学 Redis，每天一节" in store.block("study_profile")["value"]
    assert store.db.execute("SELECT status FROM tasks WHERE id = ?", (pid,)).fetchone()[0] == "active"
    assert "没有能放回去" in click(gw, "back")


def test_nothing_related_means_no_model_call(tmp_path):
    gw, _, store, clock, ch = world(tmp_path, extract=[{**CHANGED, "changed": [{"quote": "周末不去爬山了", "what": "不去爬山"}]}])
    say(gw, "周末不去爬山了，膝盖疼")
    router = gw.memory.llm.completions
    assert router.calls["follow"] == [] and not ch.cards and not store.kv_get(follow.TODO)


def test_the_name_on_the_list_and_the_plan_file_lead_to_a_job_that_shares_no_words_with_what_was_said(tmp_path):
    """嘴上说的和清单上的叫法不一样：抽取时认出说的是清单上哪一件，就拿那个叫法一起找。计划文件和点了它名的任务互相带出来。"""
    gw, _, store, clock, ch = world(tmp_path, extract=[{**CHANGED, "mentioned": [1], "changed": [{"quote": "那个数据库先放一放吧", "what": "那个数据库先放着"}]}],
                                    follow=[judged(("Redis 每日提醒", DROP))])
    focus.change(store, clock, text="学 Redis", level="side")
    gw.reminders.add(Job(name="晚上打卡", prompt="照 redis-plan.md 问我做到第几节", kind="daily", at="22:00", id="j3"))
    note = gw.cfg.notes_write_dir / "redis-plan.md"
    note.write_text("# Redis 计划\n第 1 节 持久化\n", encoding="utf-8")
    places.FileBook(store, clock).wrote(note)
    say(gw, "那个数据库先放一放吧，顾不上")
    asked = gw.memory.llm.completions.calls["follow"][0][1]["content"].split("<places>")[1]
    assert "Redis 每日提醒" in asked and "晚上打卡" in asked and "计划文件「redis-plan.md」" in asked and "带身份证" not in asked
    assert "停掉" in str(ch.cards[-1])


@pytest.mark.parametrize("said, quote", [("今天先不学 Redis 了，好累", "今天先不学 Redis 了"), (SAID, "Redis 不学了"), (SAID, "Red")])
def test_only_lasting_changes_in_the_users_own_words_count(tmp_path, said, quote):
    gw, _, store, clock, ch = world(tmp_path, extract=[{**CHANGED, "changed": [{"quote": quote, "what": "不学了"}]}])
    say(gw, said)
    assert gw.memory.llm.completions.calls["follow"] == [] and not store.kv_get(follow.TODO)


def test_list_change_and_extraction_of_the_same_words_make_one_card(tmp_path):
    script = [{"tool_calls": [call("c1", "focus_set", what="学 Redis", level="parked", quote="Redis 先放一放")]}, "好，先放着。"]
    gw, _, store, clock, ch = world(tmp_path, script=script, extract=[{**CHANGED, "mentioned": [1]}], follow=[judged(("Redis 每日提醒", {**DROP, "for": 1}))])
    say(gw, SAID)
    assert len(gw.memory.llm.completions.calls["follow"]) == 1
    assert [c["header"]["title"]["content"][:4] for c in ch.cards] == ["重点改了", "你说“R"]
    assert store.kv_get(focus.LINKS)["job:j1"] == 1                                    # 顺便记住这个任务是为哪一件定的

    async def undo():
        got = gw.on_card_action(ch.cards[0]["elements"][-1]["actions"][0]["value"])
        await settle(gw)
        return got["text"]
    assert "撤回了" in asyncio.run(undo())
    assert states(store) == ["open"] and follow._get(store, 1)["state"] == "no"            # 清单撤回了，查出来的几处不用再问
    assert "处理过" in click(gw, "all")


def test_picking_goes_one_place_at_a_time(tmp_path):
    gw, _, store, clock, ch = world(tmp_path, extract=[CHANGED], follow=[judged(("Redis 每日提醒", DROP), ("正在学 Redis", DROP))])
    say(gw, SAID)
    click(gw, "pick")
    assert ch.cards[-1]["header"]["title"]["content"] == "还有 2 处"
    first = ch.cards[-1]["elements"][-1]["actions"][0]["value"]
    click(gw, "yes", n=first["n"])
    assert ch.cards[-1]["header"]["title"]["content"] == "还有 1 处"
    click(gw, "no", n=2)
    assert sorted(states(store)) == ["done", "no"] and ch.cards[-1]["header"]["title"]["content"] == "改好了"


def test_commands_pick_by_number_and_page_shows_what_is_left(tmp_path):
    gw, _, store, clock, ch = world(tmp_path, extract=[CHANGED], follow=[judged(("Redis 每日提醒", DROP), ("正在学 Redis", DROP))])
    say(gw, SAID)
    run = lambda t: asyncio.run(gw.command(t))
    assert "/重点 改 1" in run("/重点")
    page = asyncio.run(gw.request({"type": "profile_overview"}))["focus"]
    assert [p["state"] for p in page["changes"][0]["places"]] == ["open", "open"]
    assert "没有第 5 处" in run("/重点 改 1 5")
    second = page["changes"][0]["places"][1]
    page = asyncio.run(gw.request({"type": "focus_action", "action": "apply", "id": 1, "arg": str(second["n"])}))["focus"]
    assert [p["state"] for p in page["changes"][0]["places"]] == ["no", "done"] and page["changes"][0]["state"] == "done"
    assert "放回去了" in run("/重点 还原 1")
    assert "没有编号 7" in run("/重点 改 7")
    assert not any(t.name.startswith("follow") for t in gw.tools.values())                          # 改不改只有用户能定


# ---------------- 核对模型说的 ----------------
def looked(gw, quote, what, answer, *, keep=False):
    """直接查一遍。keep：存下来、发卡片。"""
    gw.memory.llm.completions.scripts["follow"] = [judged(*answer)]
    todo = [{"quote": quote, "what": what, "items": [], "origin": "fake", "tries": 0}]

    async def go():
        rows = await gw.follow.look(todo)
        if keep:
            gw.follow.put(todo, rows)
            await settle(gw)
        return rows
    return asyncio.run(go())


def test_edits_are_checked_word_by_word(tmp_path):
    gw, _, store, clock, _ = world(tmp_path)
    edit = lambda old, new: ("Redis 每日提醒", {"do": "edit", "edits": [{"old": old, "new": new}]})
    try_ = lambda old, new, quote="Redis 改学主从复制": looked(gw, quote, "换内容", [edit(old, new)])
    assert try_("哪一节", "主从复制")[0]["new"].endswith("该学 Redis 的主从复制，照 redis-plan.md 来")
    assert try_("没有这句", "主从复制") == [] and try_("Redis", "MySQL") == []                       # 摘的字不在、或者不止一处
    assert try_("哪一节", "第一节\n再加一行") == []
    tip = try_("今天", "1 月 20 日")[0]                                                             # 他没说过这个日子
    assert tip["state"] == "tip" and "1、20" in tip["why"]
    assert try_("今天", "1 月 20 日", "Redis 推迟到 1 月 20 日")[0]["state"] == "open"
    assert try_("今天", "2027-01-08", "Redis 下周五再学")[0]["state"] == "open"                       # 下周五由代码换算


def test_what_cannot_be_done_is_not_offered(tmp_path):
    gw, _, store, clock, _ = world(tmp_path)
    add_goal(store, clock, "Redis 期末考试")
    rules.add(store, clock, rules.check(store, text="讲 Redis 先画图", occasion="所有回复", quote="以后讲 Redis 先画图"))
    drop, edit = {"do": "drop"}, lambda old, new: {"do": "edit", "edits": [{"old": old, "new": new}]}
    got = looked(gw, "Redis 考试推迟到 1 月 20 日", "推迟", [("规则", edit("画图", "举例")), ("目标", edit("2027-01-10", "2027-01-20"))])
    assert [(x["name"], x["new"]) for x in got] == [("目标「Redis 期末考试」", "Redis 期末考试\n截止：2027-01-20")]          # 规则只能停，不能改字
    assert looked(gw, "Redis 考试推迟到 1 月 20 日", "推迟", [("目标", edit("期末考试", "补考"))]) == []                     # 目标的名字不改
    looked(gw, "Redis 不学了", "不学了", [("规则", drop), ("目标", drop)], keep=True)
    asyncio.run(_apply(gw, 1))
    assert rules.current(store) == [] and live_goals(store)[0]["status"] == "paused"
    asyncio.run(_back(gw, 1))
    assert len(rules.current(store)) == 1 and live_goals(store)[0]["status"] == "active"


async def _apply(gw, n):
    gw.follow.apply(n)


async def _back(gw, n):
    gw.follow.back(n)


def test_things_changed_in_between_are_left_alone(tmp_path):
    gw, _, store, clock, ch = world(tmp_path, extract=[CHANGED], follow=[judged(("Redis 每日提醒", DROP), ("正在学 Redis", DROP))])
    say(gw, SAID)
    gw.scheduler.jobs["j1"].prompt = "改过了"
    store.set_block("study_profile", "喜欢先看例子再看定义", actor="user")
    text = asyncio.run(gw.command("/重点 改 1"))
    assert "后来又改过，没有动" in text and "已经没有了" in text and "j1" in gw.scheduler.jobs


def test_feed_topics_go_and_come_back(tmp_path):
    gw, _, store, clock, _ = world(tmp_path)
    store.kv_set(BRIEF_KV, {"text": "想看 Redis", "topics": [{"name": "Redis", "terms": ["redis"]}, {"name": "评测", "terms": ["llm evaluation"]}], "avoid": []})
    looked(gw, "Redis 不看了", "不看了", [("动态话题", DROP)], keep=True)
    asyncio.run(_apply(gw, 1))
    assert [t["name"] for t in brief(store)["topics"]] == ["评测"]
    asyncio.run(_back(gw, 1))
    assert {t["name"] for t in brief(store)["topics"]} == {"评测", "Redis"}


# ---------------- 计划文件 ----------------
def write_note(gw, name, text, mode="overwrite"):
    return gw.tools["write_note"].run(path=str(gw.cfg.notes_write_dir / name), content=text, mode=mode)


def test_plan_files_orbit_wrote_are_edited_with_a_backup(tmp_path):
    gw, _, store, clock, _ = world(tmp_path)
    write_note(gw, "redis-plan.md", "# 计划\n每天学一节 Redis\n周日复盘")
    path = gw.cfg.notes_write_dir / "redis-plan.md"
    before = path.read_bytes()
    want = ("计划文件", {"do": "edit", "edits": [{"old": "每天学一节 Redis", "new": "Redis 先放着"}]})
    looked(gw, "Redis 先放一放", "放下", [want], keep=True)
    asyncio.run(_apply(gw, 1))
    assert "Redis 先放着" in path.read_text(encoding="utf-8") and [p.read_bytes() for p in (gw.cfg.home / "backups" / "notes").iterdir()] == [before]
    asyncio.run(_back(gw, 1))
    assert path.read_bytes() == before

    looked(gw, "Redis 先放一放", "放下", [("计划文件", {"do": "drop"})], keep=True)
    asyncio.run(_apply(gw, 2))
    assert path.read_text(encoding="utf-8").startswith("> 2026-12-29 起不照这份做了：“Redis 先放一放”\n\n# 计划")


def test_files_the_user_touched_only_get_a_suggestion(tmp_path):
    gw, _, store, clock, _ = world(tmp_path)
    write_note(gw, "redis-plan.md", "每天学一节 Redis")
    path = gw.cfg.notes_write_dir / "redis-plan.md"
    path.write_text("每天学一节 Redis\n我自己加的", encoding="utf-8")
    got = looked(gw, "Redis 先放一放", "放下", [("计划文件", {"do": "edit", "edits": [{"old": "每天学一节 Redis", "new": "Redis 先放着"}]})], keep=True)
    assert got[0]["state"] == "tip" and "你自己改过" in follow.line(got[0]) and "建议把" in follow.line(got[0])
    with pytest.raises(ToolError, match="处理过"):
        gw.follow.apply(1)
    write_note(gw, "redis-plan.md", "再加一段", mode="append")                               # 往用户改过的文件后面加，不算整个是它写的
    assert not places.FileBook(store, clock).mine(path)


def test_files_written_before_the_book_existed_are_recognised_from_the_log(tmp_path):
    gw, _, store, clock, _ = world(tmp_path)
    folder, log = gw.cfg.notes_write_dir, Session(gw.cfg.home / "sessions" / "main-old.jsonl", clock=clock.time)
    tool = {t.name: t for t in make_note_tools([folder.parent], folder)}["write_note"]
    for i, (name, text, mode) in enumerate([("a-plan.md", "第一段", "overwrite"), ("a-plan.md", "第二段", "append"), ("b-plan.md", "计划", "overwrite")]):
        args = {"path": str(folder / name), "content": text, "mode": mode}
        clock.advance(seconds=1)
        log.add_message({"role": "assistant", "content": None, "tool_calls": [{"id": f"c{i}", "type": "function", "function": {"name": "write_note", "arguments": json.dumps(args)}}]})
        log.add_message({"role": "tool", "tool_call_id": f"c{i}", "content": tool.run(**args)})
    (folder / "b-plan.md").write_text("我改过", encoding="utf-8")
    keys = {p.title: p.hands_off for p in places.inventory(gw) if p.key.startswith("file:")}
    assert keys == {"a-plan.md": ""}


# ---------------- 点头之前、断网、放下的又捡起来 ----------------
def test_due_jobs_read_the_new_words_until_the_user_decides(tmp_path):
    gw, llm, store, clock, ch = world(tmp_path, script=["好。", "NO_REPLY"], extract=[CHANGED],
                                      follow=[judged(("Redis 每日提醒", DROP), ("带身份证", {"do": "drop"}))])
    gw.scheduler.jobs["j2"].prompt = "带 Redis 那本书"
    add_path(store, clock)
    say(gw, SAID)
    n = len(ch.sent)
    asyncio.run(gw.jobs.run(gw.scheduler.jobs["j1"]))
    asked = llm.seen[-1][-1]["content"]
    assert "用户说过“Redis 先放一放吧”" in asked and "NO_REPLY" in asked and len(ch.sent) == n
    asyncio.run(gw.jobs.run(gw.scheduler.jobs["j2"]))
    assert ch.sent[-1].startswith("⏰ 提醒：带 Redis 那本书\n（你说过“Redis 先放一放吧”") and "/重点 改 1" in ch.sent[-1]


def test_waiting_to_stop_things_leave_the_morning_plan(tmp_path):
    gw, _, store, clock, _ = world(tmp_path)
    pid = add_path(store, clock)
    offered = lambda: [c for c in plan_candidates(store, clock) if c.get("of") == f"task:{pid}"]
    had = offered()
    looked(gw, "Redis 先放一放", "放下", [("Redis 入门", DROP)], keep=True)
    assert had and offered() == []


def test_offline_changes_are_kept_and_checked_later(tmp_path):
    def broken(messages):
        raise ConnectionError("断网")
    gw, _, store, clock, ch = world(tmp_path, extract=[CHANGED], follow=[broken, judged(("Redis 每日提醒", DROP))])
    say(gw, SAID)
    assert store.kv_get(follow.TODO)[0]["tries"] == 1 and not ch.cards

    async def hour():
        await gw.jobs.hourly()
        await settle(gw)
    asyncio.run(hour())
    assert not store.kv_get(follow.TODO) and ch.cards


def test_picking_it_up_again_offers_to_put_things_back(tmp_path):
    gw, _, store, clock, ch = world(tmp_path, follow=[judged(("Redis 每日提醒", DROP))])

    async def go(*commands):
        for c in commands:
            await chat(gw, c)
    asyncio.run(go("/重点 同时 学 Redis", "/重点 放下 1", "/重点 改 1"))
    assert "j1" not in gw.scheduler.jobs
    asyncio.run(go("/重点 同时 学 Redis"))
    assert ch.cards[-1]["header"]["title"]["content"] == "「学 Redis」又开始了，要放回去吗？"
    click(gw, "back")
    assert "j1" in gw.scheduler.jobs


# ---------------- 每晚兜底 ----------------
@pytest.mark.parametrize("text, day", [("每日提醒（截至 12/31）", "2026-12-31"), ("截止到 2026-12-30 的打卡", "2026-12-30"), ("有效期到 1 月 5 日", None),
                                       ("到 12 月 25 日的火车", None), ("看看今天的题", None)])
def test_expired_dates_in_job_names(text, day):
    got = follow._expired(text, date(2027, 1, 1))
    assert (got and got.isoformat()) == day


def test_evening_asks_about_jobs_past_their_date_once(tmp_path):
    gw, _, store, clock, _ = world(tmp_path)
    gw.reminders.add(Job(name="刷题提醒（截至 12/30）", prompt="看看今天刷哪几题", kind="daily", at="21:00", id="j3"))
    assert gw.follow.evening() is None
    clock.advance(days=1)
    s = gw.follow.evening()
    assert "刷题提醒（截至 12/30）" in s.text and "写着截至 12 月 30 日" in s.text and "/重点 改 1" in s.text and gw.memory.llm.completions.calls["follow"] == []
    s = gw.follow.evening()                            # 没发成，重写一份：还是这一条，不会记两遍
    s.sent()
    assert gw.follow.evening() is None and len(follow.changes(store, "open")) == 1
    asyncio.run(_apply(gw, 1))
    assert "j3" not in gw.scheduler.jobs


def test_unanswered_card_comes_up_once_more_in_the_evening(tmp_path):
    gw, _, store, clock, _ = world(tmp_path, extract=[CHANGED], follow=[judged(("Redis 每日提醒", DROP))])
    say(gw, SAID)
    assert gw.follow.evening() is None                 # 刚发的不催
    clock.advance(hours=10)
    s = gw.follow.evening()
    assert "Redis 每日提醒" in s.text
    s.sent()
    assert gw.follow.evening() is None
