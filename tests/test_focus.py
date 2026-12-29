"""重点清单（D100 第 1 步）：分三档、说了就改能撤回、早报和定时任务照它走、到日子和好久没提时问一句。"""
import asyncio
import json
from datetime import date, datetime

import pytest

from helpers import FakeLLM, Router, ask_page, call, compose_evening_checkin, make_gateway, make_memory, plan_candidates
from myagent.personal import focus
from myagent.personal.channels import Inbound
from myagent.personal.dates import end_named
from myagent.personal.focus_actions import tidy
from myagent.personal.memory import dream
from myagent.personal.scheduler import Job
from myagent.tools import ToolError

START = datetime(2026, 12, 29, 10, 0)


def put(store, clock, text, level="side", until=None, **kw):
    return focus.change(store, clock, text=text, level=level, until=until, **kw)["item"]


def press(gw, value):
    """真的渠道都在事件循环里点按钮。"""
    async def go():
        got = gw.on_card_action(value)
        await gw.memory.drain()
        return got
    return asyncio.run(go())


def shape(store):
    return [(x["level"], x["text"]) for x in focus.items(store)]


# ---------------- 三档 ----------------
def test_new_main_moves_the_old_one_down_and_undo_puts_everything_back(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    put(store, clock, "期末复习", "main", "2027-01-10")
    got = focus.change(store, clock, text="毕业设计", level="main")
    assert got["moved"]["to"] == "side" and "挪到「同时在做」" in focus.told(got)
    assert shape(store) == [("main", "毕业设计"), ("side", "期末复习")]
    block = store.block("current_focus")["value"]
    assert block.splitlines()[0].startswith("主线：[2] 毕业设计（2026-12-29 起") and "同时在做：[1] 期末复习（2026-12-29 起，到 2027-01-10" in block
    focus.undo(store, clock)
    assert shape(store) == [("main", "期末复习")] and focus.get(store, 1)["until"] == "2027-01-10"
    focus.undo(store, clock)                     # 再往前的一次也撤得掉
    assert not focus.started(store) and store.block("current_focus")["value"] == ""
    with pytest.raises(ToolError, match="没有能撤回"):
        focus.undo(store, clock)


def test_full_levels_ask_instead_of_dropping_something(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    put(store, clock, "期末复习", "main")
    for t in ("练字", "健身", "读书会"):
        put(store, clock, t)
    with pytest.raises(ToolError, match="练字、健身、读书会"):
        put(store, clock, "学吉他")
    got = focus.change(store, clock, text="毕业设计", level="main")          # 同时在做满了：原来的主线先放着，不挤掉别的
    assert got["moved"]["to"] == "parked" and len(focus.items(store, "side")) == 3


def test_undo_refuses_when_the_items_changed_again(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    first = focus.change(store, clock, text="期末复习", level="main")
    clock.advance(seconds=60)
    focus.change(store, clock, item=1, until="2027-01-10")
    with pytest.raises(ToolError, match="之后又改过"):
        focus.undo(store, clock, first["log"])


def test_parked_item_loses_its_deadline_and_old_deadline_does_not_come_back(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    put(store, clock, "期末复习", "main", "2026-12-31")
    clock.advance(seconds=5 * 86400)
    focus.change(store, clock, item=1, level="side")                    # 期限已经过了，换档时不能还算着旧日子
    assert focus.get(store, 1)["until"] is None
    with pytest.raises(ToolError, match="已经过了"):
        focus.change(store, clock, item=1, until="2026-12-31")


@pytest.mark.parametrize("said, day", [("到 1 月 10 日", "2027-01-10"), ("下周五", "2027-01-08"), ("月底", "2026-12-31"), ("一月底", "2027-01-31"),
                                       ("再延三天", "2027-01-01"), ("两周", "2027-01-12"), ("后天", "2026-12-31"), ("第三天", None), ("先这样", None)])
def test_end_named_reads_what_people_say(said, day):
    got = end_named(said, date(2026, 12, 29))
    assert (got and got.isoformat()) == day


# ---------------- 说了就改 ----------------
def talk(tmp_path, said, **args):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [{"tool_calls": [call("c1", "focus_set", **args)]}, "好。"], Router(), start=START)
    asyncio.run(_say(gw, said))
    return gw, llm, memory.store, chans["fake"]


async def _say(gw, text):
    await gw.handle(Inbound("fake", text))
    while gw.busy() or gw.background:
        await asyncio.sleep(0)
    await gw.memory.drain()


def test_saying_it_changes_the_list_at_once_with_an_undo_card(tmp_path):
    said = "最近主要在准备期末，到 1 月 10 日，考完接着做毕业设计"
    gw, llm, store, ch = talk(tmp_path, said, what="期末复习", level="main", quote="最近主要在准备期末", until="1 月 10 日", next="毕业设计")
    x = focus.items(store, "main")[0]
    assert (x["text"], x["until"], x["next"], x["quote"]) == ("期末复习", "2027-01-10", "毕业设计", "最近主要在准备期末")
    assert not ch.asked                          # 不用批：说出口的直接改
    card = ch.cards[-1]
    assert card["header"]["title"]["content"] == "重点改了" and "接着做「毕业设计」" in str(card)
    value = card["elements"][-1]["actions"][0]["value"]
    assert "撤回了" in press(gw, value)["text"] and focus.items(store) == []
    assert "期末复习" not in store.block("current_focus")["value"]


@pytest.mark.parametrize("said, args, why", [
    ("今天先不背单词了，好累", dict(what="背单词", level="parked", quote="今天先不背单词了"), "只管今天"),
    ("帮我看看这道题", dict(what="背单词", level="main", quote="最近主要在背单词"), "不是用户刚说过的话"),
    ("最近主要在准备期末", dict(what="期末复习", level="main", quote="最近主要在准备期末", until="1 月 10 日"), "他没说过"),
])
def test_guards_stop_changes_the_user_did_not_ask_for(tmp_path, said, args, why):
    gw, llm, store, ch = talk(tmp_path, said, **args)
    assert why in llm.seen[1][-1]["content"] and not focus.started(store) and not ch.cards


def test_not_today_but_whenever_goes_to_the_put_aside_level(tmp_path):
    """“不是今天就练”说的不是只管今天。"""
    _, _, store, _ = talk(tmp_path, "吉他不是今天就练，有空再说", what="学吉他", level="parked", quote="吉他不是今天就练，有空再说")
    assert shape(store) == [("parked", "学吉他")]


def test_from_today_on_is_lasting(tmp_path):
    _, _, store, _ = talk(tmp_path, "从今天开始主要准备期末", what="期末复习", level="main", quote="从今天开始主要准备期末")
    assert shape(store) == [("main", "期末复习")]


def test_commands_and_page_buttons_use_the_same_operation(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=START)
    run = lambda t: asyncio.run(gw.command(t))
    assert "说一句" in run("/重点") or "直接跟我说" in run("/重点")
    assert "主线：期末复习（到 1 月 10 日）" in run("/重点 主线 期末复习 到 1 月 10 日")
    assert "同时在做：练字" in run("/重点 同时 练字")
    assert "没认出" in run("/重点 延 1 差不多就行")
    assert "到 1 月 20 日" in run("/重点 延 1 1 月 20 日")
    assert "先放着：练字" in run("/重点 放下 2")
    assert run("/重点").startswith("**主线**") and "用法" in run("/重点")
    assert "用法" in run("/重点 随便写点什么")

    res = asyncio.run(gw.request({"type": "focus_action", "action": "level", "id": 2, "arg": "side"}))
    assert res["type"] == "focus_result" and [x["level"] for x in res["focus"]["items"]] == ["main", "side"]
    res = asyncio.run(gw.request({"type": "focus_action", "action": "until", "id": 1, "arg": "2027-01-15"}))
    assert res["focus"]["items"][0]["until"] == "2027-01-15"
    assert asyncio.run(gw.request({"type": "focus_action", "action": "undo"}))["focus"]["items"][0]["until"] == "2027-01-20"
    assert asyncio.run(gw.request({"type": "focus_action", "action": "wipe"}))["type"] == "error"
    assert [x["text"] for x in ask_page(gw, "profile_overview")["focus"]["items"]] == ["期末复习", "练字"]


# ---------------- 旧的近期重心 ----------------
OLD = "11 月做小程序（2026-11-02）\n主要准备期末，1 月 10 日考完（2026-12-10）\n有空再学吉他（2026-12-01）"


def test_old_text_becomes_a_draft_and_counts_only_after_the_user_agrees(tmp_path):
    bg = FakeLLM(completions=[json.dumps({"items": [
        {"text": "期末复习", "level": "main", "until": "2027-01-10", "next": "", "from": ["o1"]},
        {"text": "学吉他", "level": "parked", "until": "2027-02-01", "next": "出国留学", "from": ["o2"]},          # 日期和下一步都不是记录里的
        {"text": "减肥", "level": "side", "from": ["o9"]}]})])                                                # 没有依据
    gw, _, memory, clock, chans = make_gateway(tmp_path, [], start=START)
    memory.llm, store = bg, memory.store
    store.set_block("current_focus", OLD, actor="user")

    draft = asyncio.run(tidy(bg, store, clock))
    assert [(r["level"], r["text"], r["until"], r["next"]) for r in draft["rows"]] == [("main", "期末复习", "2027-01-10", ""), ("parked", "学吉他", None, "")]
    assert store.block("current_focus")["value"] == OLD and not focus.started(store)                      # 点头之前什么都没变
    assert "期末复习" in asyncio.run(gw.command("/重点 用"))
    assert shape(store) == [("main", "期末复习"), ("parked", "学吉他")]
    assert focus.old_text(store) == OLD                                                                  # 没写进来的收着，没删
    asyncio.run(gw.command("/重点 撤回"))
    assert store.block("current_focus")["value"] == OLD


def test_saying_the_main_line_first_keeps_the_old_text_aside(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    store.set_block("current_focus", OLD, actor="user")
    put(store, clock, "毕业设计", "main")
    assert "小程序" not in store.block("current_focus")["value"] and focus.old_text(store) == OLD


def test_evening_offers_once_to_tidy_the_old_text(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=START)
    store = memory.store
    store.set_block("current_focus", OLD, actor="user")
    s = focus.evening(store, clock)
    assert "3 行" in s.text and "/重点 整理" in s.text
    s.sent()
    assert focus.evening(store, clock) is None


# ---------------- 照它走 ----------------
def test_plan_puts_main_first_and_leaves_parked_things_out(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    store.add_reminder("r1", "提交开题报告", clock.time() + 18 * 3600, "mail:1")
    with store.db:
        for i, title in enumerate(("Redis 持久化", "高数 泰勒展开")):
            store.db.execute("INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, importance, created_at) VALUES(?,?,?,1,1.0,?,?,1.0,?)",
                             (f"s{i}", title, f"Spots/{i}.md", clock.time() - 9 * 86400, clock.time() - 86400, clock.time()))
    put(store, clock, "期末复习", "main", "2027-01-10")
    put(store, clock, "练字")
    put(store, clock, "学 Redis", "parked")
    got = plan_candidates(store, clock)
    assert [x["title"] for x in got] == ["提交开题报告", "主线：期末复习", "复习概念：高数 泰勒展开", "练字"]
    assert got[1]["detail"] == "到 1 月 10 日，还有 12 天"

    focus.change(store, clock, item=3, level="main")                    # 学 Redis 变主线：有具体的事就不用光写一行主线
    got = plan_candidates(store, clock)
    assert [x["title"] for x in got][:2] == ["提交开题报告", "复习概念：Redis 持久化"] and got[1]["detail"].startswith("主线「学 Redis」")
    store.kv_set(focus.LINKS, {"review_spot:s0": 2, "review_spot:s1": 3})      # 后台标过的听后台的
    assert "高数" in plan_candidates(store, clock)[1]["title"]


def job(name="期末 每日提醒", kind="daily", handler="agent", id="j1"):
    return Job(name=name, prompt="看看今天该复习什么", kind=kind, at="21:00" if kind == "daily" else "2027-01-02T21:00", handler=handler, id=id)


def test_jobs_of_a_finished_main_line_wait_until_the_user_decides(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, ["今天复习第三章。"] * 3, start=START)
    store = memory.store
    put(store, clock, "期末复习", "main", "2026-12-30", next_step="毕业设计")
    for j in (job(), job("期末 考场确认", kind="once", handler="reminder", id="j2")):
        gw.scheduler.jobs[j.id] = j
    run = lambda i: asyncio.run(gw.jobs.run(gw.scheduler.jobs[i]))
    run("j1")
    assert len(llm.seen) == 1 and len(chans["fake"].sent) == 1
    clock.advance(seconds=86400)                                       # 12-30：最后一天，晚上问
    s = focus.evening(store, clock, gw.jobs.lasting())
    assert "主线「期末复习」今天到日子了" in s.text and "之后做「毕业设计」" in s.text and "「期末 每日提醒」先停着" in s.text and "考场确认" not in s.text
    s.sent()
    assert focus.evening(store, clock, gw.jobs.lasting()) is None       # 问过了，不每晚追着问
    clock.advance(seconds=86400)
    run("j1")
    assert len(llm.seen) == 1 and len(chans["fake"].sent) == 1      # 没回答：不跑、不发
    assert store.db.execute("SELECT status FROM reminder_log WHERE job_id = 'j1' ORDER BY id DESC").fetchone()[0] in ("skipped", "scheduled")
    run("j2")
    assert len(chans["fake"].sent) == 2                            # 一次性的提醒照发
    m = focus.morning(store, clock, gw.jobs.lasting())
    assert "「期末 每日提醒」先停着" in m.text
    m.sent()
    assert focus.morning(store, clock, gw.jobs.lasting()) is None
    asyncio.run(gw.command("/重点 延 1 再延三天"))
    run("j1")
    assert len(llm.seen) == 2                                          # 说了就接着跑


def test_job_for_something_put_aside_is_told_not_to_push(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, ["NO_REPLY"], start=START)
    put(memory.store, clock, "期末复习", "parked", quote="期末先放一放")
    gw.scheduler.jobs["j1"] = job()
    asyncio.run(gw.jobs.run(gw.scheduler.jobs["j1"]))
    asked = llm.seen[0][-1]["content"]
    assert "期末先放一放" in asked and "别再催" in asked and not chans["fake"].sent


# ---------------- 问 ----------------
def test_quiet_items_get_one_question_and_buttons_do_what_they_say(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=START)
    store = memory.store
    put(store, clock, "毕业设计", "main")
    put(store, clock, "练字")
    clock.advance(seconds=8 * 86400)
    s = focus.evening(store, clock)
    assert "「毕业设计」有 8 天没听你提了" in s.text
    values = {b["value"]["action"]: b["value"] for b in s.elements[0]["actions"]}
    assert press(gw, values["keep"])["text"] == "好，接着做。" and focus.evening(store, clock) is None
    clock.advance(seconds=8 * 86400)
    s = focus.evening(store, clock)
    assert "毕业设计" in s.text                                         # 一晚只问一件，主线先问
    s.sent()
    assert "「练字」" in focus.evening(store, clock).text
    assert "先放着：毕业设计" in press(gw, values["park"])["text"]
    assert "已经是「先放着」" in press(gw, values["park"])["text"]


def test_answering_the_question_next_day_brings_the_hint_along(tmp_path):
    gw, llm, memory, clock, _ = make_gateway(tmp_path, ["好。", "好。"], start=START)
    store = memory.store
    put(store, clock, "期末复习", "main", "2026-12-29")
    focus.evening(store, clock).sent()
    clock.advance(seconds=10 * 3600)
    asyncio.run(_say(gw, "再延三天吧"))
    assert "<focus_question>清单里的 [1]「期末复习」" in str(llm.seen[0][-1]["content"])
    clock.advance(seconds=2 * 86400)
    asyncio.run(_say(gw, "早"))
    assert "<focus_question>" not in str(llm.seen[1][-1]["content"])


def test_extend_button_counts_from_today_when_late(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=START)
    store = memory.store
    put(store, clock, "期末复习", "main", "2026-12-29")
    clock.advance(seconds=4 * 86400)
    value = {"kind": "focus_ask", "action": "extend", "item": 1}
    assert "到 1 月 5 日" in press(gw, value)["text"]


def test_evening_message_carries_the_question(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    put(memory.store, clock, "期末复习", "main", "2026-12-29")
    text = asyncio.run(compose_evening_checkin(memory.store, FakeLLM(), clock))["text"]
    assert "主线「期末复习」今天到日子了" in text and "直接回我一句就行" in text


def test_dream_no_longer_drops_lines_that_do_not_fit(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    put(store, clock, "期末复习", "main")
    store.set_block("study_profile", "\n".join(f"{i}. " + "学" * 150 for i in range(5)), actor="user")
    mid = store.add("fact", "用户喜欢先看例子", importance=8, source={"origin": "owner"})
    ops = [{"block": "study_profile", "op": "add", "text": "先看例子再看定义" * 8, "evidence": [mid]},
           {"block": "current_focus", "op": "add", "text": "写进近期重心", "evidence": [mid]}]                # 由清单管，不归它
    p = asyncio.run(dream.generate_dream_proposal(FakeLLM(completions=[json.dumps({"ops": ops}, ensure_ascii=False)]), store, clock, force=True))
    assert p["ops"] == [] and p["left_out"][0]["block"] == "study_profile" and "放不下" in dream.format_dream_proposal(p, compact=True)
    store.kv_set("dream_last_mem_id", 0)
    ops.append({"block": "study_profile", "op": "remove", "line": 1, "evidence": [mid]})                  # 先腾地方再加，写在后面也算
    p = asyncio.run(dream.generate_dream_proposal(FakeLLM(completions=[json.dumps({"ops": ops}, ensure_ascii=False)]), store, clock, force=True))
    assert [op["op"] for op in p["ops"]] == ["remove", "add"] and p["left_out"] == []


def test_sorting_papers_ignores_what_is_put_aside(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    store.set_block("current_focus", "旧文字", actor="user")
    assert focus.active_text(store) == "旧文字"                       # 还没有清单：照旧读那一块
    put(store, clock, "期末复习", "main")
    put(store, clock, "学 Redis", "parked")
    assert focus.active_text(store) == "期末复习"


def test_the_list_is_part_of_the_memory_export(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], Router(), start=START)
    put(memory.store, clock, "期末复习", "main", "2027-01-10", quote="主要复习期末")
    asyncio.run(gw.command("/memory export"))
    asyncio.run(gw.command("/memory export json"))
    out = {p.suffix: p.read_text(encoding="utf-8") for p in (gw.cfg.home / "exports").glob("*-global.*")}
    assert "## 重点清单" in out[".md"] and "- 主线：期末复习（到 1 月 10 日）" in out[".md"] and '"quote": "主要复习期末"' in out[".json"]
