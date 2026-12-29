"""D93：一份作答只算一次分；测验题存档，判错了能作废、改判、恢复，掌握度从头重放；旧库补账。全部离线。"""
import asyncio
import json
import random
from datetime import datetime

import pytest

from helpers import Router, call, make_gateway, make_memory, say
from myagent.extensions.learning import answers, kb, profile, quiz
from myagent.extensions.learning import goal as learning
from myagent.extensions.learning import misconceptions as mc
from myagent.extensions.learning.mastery import STATE, record_mastery_event, replay
from myagent.personal import goals
from myagent.personal.tasks import create_task, get_task
from myagent.session import OUTSIDE, Session
from myagent.tools import ToolError

START = datetime(2026, 12, 12, 20, 0)
HASH_ANSWER = "哈希表靠哈希函数把键映射到桶，元素再多查找也不会变慢，跳表怎么分层我忘了"


def _spot(store, clock, sid, title):
    with store.db:
        store.db.execute("INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, last_seen, lapses, importance, created_at)"
                         " VALUES (?, ?, ?, 0, 1.0, NULL, ?, ?, 0, 1.0, ?)", (sid, title, f"Spots/{title}.md", clock.time(), clock.time(), clock.time()))


def _state(store, sid):
    return {k: v for k, v in dict(store.db.execute("SELECT * FROM spots WHERE id = ?", (sid,)).fetchone()).items() if k in STATE}


def _live(store, sid):
    return [(e["kind"], e["grade"]) for e in store.db.execute(
        "SELECT * FROM mastery_events WHERE spot_id = ? AND kind != 'exposure' AND voided_at IS NULL ORDER BY ts, id", (sid,))]


def _answer(store, clock, topic, said, result, *, hints=0, misconception="", question="说说看？"):
    """不经过模型走一遍：出一道题、（要提示）、判分、结束。返回作答编号。"""
    quiz.begin(store, clock, topic)
    quiz.next_item(store, clock, event_index=0, session_name="s.jsonl")
    for _ in range(hints):
        quiz.hint(store)
    quiz.grade(store, clock, result=result, quote=said, misconception=misconception,
               where={"session": "s.jsonl", "start": 0, "stop": 9, "turns": [said], "question": question})
    quiz.next_item(store, clock, event_index=9)
    quiz.cancel(store)
    return store.db.execute("SELECT MAX(id) FROM quiz_answers").fetchone()[0]


# ---------------- 一句话只算一次 ----------------
def test_a_quiz_answer_counts_once_and_other_things_in_it_still_count(tmp_path):
    """真实库里的四次重复计分：判完分以后，后台分类器又从同一句作答里记了一条，还把答错的记成答对。"""
    ev = lambda sid, type_, quote, **kw: {"spot_id": sid, "evidence_type": type_, "quote": quote, "question": None, "misconception": None, **kw}
    router = Router(spot_evidence=[
        {"evidences": [ev("s-hash", "asked_again_basic", "桶是什么意思")]},                       # 还没判分时的反问
        {"evidences": [
            ev("s-hash", "answered_correctly", "哈希表靠哈希函数把键映射到桶", question="跳表怎么分层？"),   # 同一份作答，换了一段摘
            ev("s-array", "said_forgot", "跳表怎么分层我忘了"),                              # 说到的别的知识点
            ev("s-hash", "stated_misconception", "元素再多查找也不会变慢，跳表", misconception="换个说法的同一个误解"),
            ev("s-hash", "stated_misconception", "把键映射到桶", misconception="另一个误解")]},
        {"evidences": [ev("s-hash", "explained_own_words", "冲突多了就退化")]},                   # 测验结束以后又聊到
    ])

    async def scenario():
        gw, llm, memory, clock, _ = make_gateway(tmp_path, [
            {"content": "", "tool_calls": [call("n1", "quiz_next")]},
            "第 1 题：哈希表为什么快？",
            "就是存放元素的格子。再想想？",
            {"content": "", "tool_calls": [call("g1", "quiz_grade", result="incorrect", quote="元素再多查找也不会变慢",
                                                misconception="以为查找永远不会变慢")]},
            {"content": "", "tool_calls": [call("n2", "quiz_next")]},
            "考完了。",
            "对，退化成链表。",
        ], router, start=START)
        store = memory.store
        _spot(store, clock, "s-hash", "哈希表")
        await say(gw, "/测验 哈希表")
        _spot(store, clock, "s-array", "跳表和链表")
        clock.advance(minutes=1)
        await say(gw, "桶是什么意思")
        assert _live(store, "s-hash") == []                                     # 还没答完，反问不扣分
        clock.advance(minutes=1)
        await say(gw, HASH_ANSWER)
        assert _live(store, "s-hash") == [("review", "again")]                  # 只有测验那一次
        assert _state(store, "s-hash")["level"] == 0
        assert _live(store, "s-array") == [("raw", "again")]                    # 别的知识点照记
        assert {(m["text"], m["status"]) for m in mc.list_for_spot(store, "s-hash")} == {
            ("以为查找永远不会变慢", "repairing"), ("另一个误解", "suspected")}
        assert store.db.execute("SELECT text FROM questions").fetchone()[0] == "跳表怎么分层？"      # 疑问不是分数，照记
        row = answers.need(store, 1)
        assert row["question"] == "第 1 题：哈希表为什么快？" and row["answer"] == f"桶是什么意思\n{HASH_ANSWER}"
        assert (row["qtype"], row["hints"], row["result"], row["verdict"]) == ("recall", 0, "incorrect", "incorrect")
        clock.advance(minutes=5)
        await say(gw, "冲突多了就退化")
        assert _live(store, "s-hash") == [("review", "again"), ("raw", "good")]     # 测验以外说的话照常算
        assert "没答上来" not in str(llm.seen) and len(router.calls["spot_evidence"]) == 3

    asyncio.run(scenario())


def test_the_same_misconception_is_not_recorded_again_when_the_question_was_about_it(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    _spot(store, clock, "s1", "PPO")
    mc.add_misconception(store, clock, spot_id="s1", text="以为不用参考策略", quote="PPO 不看旧策略", source="quiz")
    _answer(store, clock, "PPO", "旧策略根本没用上", "incorrect", misconception="还是以为不用参考策略")
    turn = {"text": "旧策略根本没用上", "at": 3}
    assert answers.lookup(store, "session:s.jsonl", lambda: None)(turn)["targets"]
    assert answers.lookup(store, "session:other.jsonl", lambda: None)(turn) is None      # 别的会话里的话不算
    assert answers.lookup(store, "session:s.jsonl", lambda: None)({**turn, "at": 9}) is None


# ---------------- 重放 ----------------
def test_replay_gives_exactly_what_was_recorded(tmp_path):
    """重放和平时记分用同一个函数：随便什么顺序的证据，从头算一遍都和一条条记的一样。"""
    memory, clock = make_memory(tmp_path, start=START)
    store, rng = memory.store, random.Random(93)
    from myagent.extensions.learning.mastery import grade_answer
    for n in range(30):
        sid = f"s{n}"
        _spot(store, clock, sid, f"概念{n}")
        for _ in range(rng.randint(0, 8)):
            clock.advance(hours=rng.randint(1, 90))
            kind = rng.choice(["raw", "review", "note", "exposure"])
            if kind == "review":
                qtype, hints, result = rng.choice(["recall", "explain", "apply", "transfer"]), rng.randint(0, 3), rng.choice(["correct", "partial", "incorrect"])
                g, lvl, drop = grade_answer(result, hints, qtype)
                record_mastery_event(store, clock, spot_id=sid, kind=kind, grade=g, level_evidence=lvl, qtype=qtype, hint_level=hints, result=result, drop_to=drop)
            else:
                record_mastery_event(store, clock, spot_id=sid, kind=kind, grade=rng.choice(["again", "hard", "good", "easy"]) if kind == "raw" else "none",
                                     level_evidence=rng.randint(0, 3))
        assert replay(store, sid) == pytest.approx(_state(store, sid))


# ---------------- 作废、改判、恢复 ----------------
def test_void_regrade_and_restore(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=START)
    store = memory.store
    cmd = lambda text: asyncio.run(gw.command(text))
    _spot(store, clock, "s1", "哈希表")
    fresh = _state(store, "s1")
    assert "还没有测验记录" in cmd("/测验 记录")
    n = _answer(store, clock, "哈希表", "靠排好序才快", "incorrect", misconception="以为靠排序", question="哈希表为什么快？")
    wrong = _state(store, "s1")
    assert wrong["lapses"] == 1 and mc.list_for_spot(store, "s1")[0]["status"] == "repairing"
    text = cmd(f"/测验 记录 {n}")
    assert "题目：哈希表为什么快？" in text and "你的作答：靠排好序才快" in text and "答错" in text and "复述题" in text
    assert f"#{n}" in cmd("/测验 记录 哈希") and "没有「红黑树」" in cmd("/测验 记录 红黑树")

    clock.advance(hours=1)
    out = cmd(f"/测验 作废 {n} 题目有歧义")
    assert "改成了「已作废」" in out and f"/测验 恢复 {n}" in out and "误解「以为靠排序」也撤掉了" in out
    assert _state(store, "s1") == fresh and _live(store, "s1") == [] and not mc.list_for_spot(store, "s1")
    old = store.db.execute("SELECT * FROM mastery_events WHERE spot_id = 's1'").fetchone()
    assert old["void_reason"] == "作废：题目有歧义" and old["voided_at"] and old["result"] == "incorrect"      # 原来那条还在
    assert "已作废（原来判答错）" in cmd("/测验 记录") and "题目有歧义" in cmd(f"/测验 记录 {n}")
    assert "不用改" in cmd(f"/测验 作废 {n}")

    out = cmd(f"/测验 改判 {n} 部分对")
    assert "「已作废」改成了「部分对」" in out and "重新算数" in out
    s = _state(store, "s1")
    assert (s["level"], round(s["half_life_days"], 2), s["lapses"]) == (0, 1.2, 0)
    assert s["last_review"] == old["ts"] and mc.list_for_spot(store, "s1")[0]["status"] == "repairing"      # 按当时答的时间算

    assert "「部分对」改成了「答对」" in cmd(f"/测验 改判 {n} 对") and not mc.list_for_spot(store, "s1")
    assert _state(store, "s1")["level"] == 1
    out = cmd(f"/测验 恢复 {n}")
    assert "「答对」改成了「答错」" in out and "改回来" not in out
    assert _state(store, "s1") == wrong and _live(store, "s1") == [("review", "again")]
    assert [f["to"] for f in answers.need(store, n)["fixes"]] == ["void", "partial", "correct", "incorrect"]
    for bad in ("/测验 作废", "/测验 作废 题目", f"/测验 改判 {n}", f"/测验 改判 {n} 满分"):
        assert cmd(bad).startswith("用法：")
    assert "没有第 99 条" in cmd("/测验 作废 99")


def test_later_answers_survive_a_void(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    for sid in ("a", "b"):
        _spot(store, clock, sid, {"a": "哈希表", "b": "跳表"}[sid])
    first = _answer(store, clock, "哈希表", "不会", "incorrect")
    clock.advance(days=1)
    for topic in ("哈希表", "跳表"):
        _answer(store, clock, topic, "靠哈希函数分桶", "correct")
    answers.fix(store, clock, first, "void")
    assert {k: _state(store, "a")[k] for k in ("level", "half_life_days", "lapses")} == {k: _state(store, "b")[k] for k in ("level", "half_life_days", "lapses")}


def test_model_cannot_raise_a_grade_on_an_appeal(tmp_path):
    """申诉不是掌握证明：往高改要拿当时作答里的原话，事后补充的解释不行；作废和往低改不用。每次都要用户点确认。"""
    async def scenario():
        gw, llm, memory, clock, chans = make_gateway(tmp_path, [], start=START, approvals=["once", "once"])
        store = memory.store
        _spot(store, clock, "s1", "哈希表")
        n = _answer(store, clock, "哈希表", "靠哈希函数把键分到桶里", "incorrect")
        fix = gw.tools["quiz_fix"]
        with pytest.raises(ToolError, match="照抄一段"):
            await fix.call(answer_id=n, verdict="correct", reason="用户说他懂", quote="其实我知道负载因子")
        with pytest.raises(ToolError, match="照抄一段"):
            await fix.call(answer_id=n, verdict="partial", reason="用户说他懂")
        with pytest.raises(ToolError, match="reason"):
            await fix.call(answer_id=n, verdict="void", reason=" ")
        with pytest.raises(ToolError, match="verdict"):
            await fix.call(answer_id=n, verdict="满分", reason="x")
        assert _live(store, "s1") == [("review", "again")]
        llm.script.extend([{"content": "", "tool_calls": [call("h", "quiz_history", ref=str(n))]},
                           {"content": "", "tool_calls": [call("f", "quiz_fix", answer_id=n, verdict="correct", reason="说到了分桶", quote="把键分到桶里")]},
                           "改好了。"])
        await say(gw, "哈希表那题我答对了吧，你判错了")
        asked, = chans["fake"].asked
        assert "从「答错」改成「答对」" in asked.summary and "把键分到桶里" in asked.summary and "说到了分桶" in asked.summary
        assert _live(store, "s1") == [("review", "good")]
        await fix.call(answer_id=n, verdict="restore", reason="用户说还是按原来的")                  # 改回最初的判分不算往高改
        assert _live(store, "s1") == [("review", "again")]
        assert "这次改不了" in fix.describe({"answer_id": n, "verdict": "correct", "reason": "x", "quote": "没说过的话"})
        assert gw.tools["quiz_history"].read_only and not fix.read_only

    asyncio.run(scenario())


def test_misconception_goes_back_to_where_it_was_unless_asked_again(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    _spot(store, clock, "s1", "PPO")
    m = mc.add_misconception(store, clock, spot_id="s1", text="以为不用裁剪", quote="不用裁剪吧", source="chat")
    status = lambda: mc.get(store, m["id"])["status"]
    n = _answer(store, clock, "PPO", "要裁剪", "correct")
    assert status() == "dismissed"
    answers.fix(store, clock, n, "void")
    assert status() == "suspected"                                  # 还没确认过，下次再问
    answers.fix(store, clock, n, "restore")
    assert status() == "dismissed"
    answers.fix(store, clock, n, "void")
    clock.advance(hours=1)
    _answer(store, clock, "PPO", "完全不用裁剪", "incorrect", misconception="还是以为不用裁剪")
    assert status() == "repairing"
    assert "以后面那次为准" in answers.fix(store, clock, n, "restore") and status() == "repairing"

    # 隔天的验证题作废：退回“待验证”，等的时间不用重新算
    clock.advance(days=2)
    was = mc.get(store, m["id"])
    v = _answer(store, clock, "PPO", "裁剪是为了限制步长", "correct")
    assert status() == "resolved"
    answers.fix(store, clock, v, "void")
    now = mc.get(store, m["id"])
    assert (now["status"], now["repaired_at"], now["resolved_at"]) == ("repairing", was["repaired_at"], None)
    answers.fix(store, clock, v, "restore")
    assert status() == "resolved"


def test_voiding_keeps_a_misconception_that_was_already_there(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    _spot(store, clock, "s1", "PPO")
    quiz.begin(store, clock, "PPO")
    m = mc.add_misconception(store, clock, spot_id="s1", text="以为不用裁剪", quote="不用裁剪吧", source="chat")      # 出题之后才从别处记下的
    quiz.next_item(store, clock, event_index=0)
    quiz.grade(store, clock, result="incorrect", quote="不用裁剪", misconception="以为不用裁剪", where={"turns": ["不用裁剪"]})
    assert mc.get(store, m["id"])["status"] == "active"
    answers.fix(store, clock, 1, "void")
    assert mc.get(store, m["id"])["status"] == "suspected"                    # 不是这道题记的，退回原样，不撤掉


def test_voiding_the_acceptance_question_reopens_the_goal(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    for sid, title in (("a", "哈希表"), ("b", "Redis")):
        _spot(store, clock, sid, title)
        record_mastery_event(store, clock, spot_id=sid, kind="raw", grade="easy", level_evidence=3)
    path = create_task(store, clock, kind="path", goal="学 Redis", space="study", status="active", steps=["a", "b"], constraints={"target_id": "b"})
    g = goals.get_goal(store, goals.commit(store, clock, goals.propose(store, clock, template="learning", title="弄懂 Redis", path_id=path["id"],
                                                                       deadline="2026-12-20")["preview_id"])["id"])
    n = _answer(store, clock, "弄懂 Redis", "换成别的缓存也一样", "correct")
    states = lambda: (goals.get_goal(store, g["id"])["status"], get_task(store, path["id"])["status"])
    assert states() == ("done", "done") and answers.need(store, n)["accepted"]
    assert "回到进行中" in answers.fix(store, clock, n, "void")
    assert states() == ("active", "active") and not learning.status(store, clock, goals.get_goal(store, g["id"]))["passed"]
    assert "验收通过" in answers.fix(store, clock, n, "restore") and states() == ("done", "done")


# ---------------- 存档 ----------------
def test_question_text_comes_from_the_log(tmp_path):
    s = Session(tmp_path / "main-1.jsonl", clock=lambda: 1.0)
    say_ = lambda text, **kw: s.add_message({"role": "assistant", "content": text}, **kw)
    s.add_message({"role": "assistant", "content": "先纠正一下", "tool_calls": [call("n", "quiz_next")]})
    start = len(s.events)
    s.add_message({"role": "tool", "content": "第 1 题", "tool_call_id": "n"})
    say_("题目：为什么？", after_external=True)
    say_("[提醒 · 该喝水了]")
    s.add_message({"role": "user", "content": "<context/>因为", }, raw="因为")
    say_("答得不错")
    assert answers.question_of(s.events, start) == f"（{OUTSIDE}）题目：为什么？"           # 后来插进来的提醒不是题面
    s.events[start + 1].pop("after_external")
    s.events[start + 1]["tainted"] = True
    assert answers.question_of(s.events, start) == answers.OUTSIDE_QUESTION
    # 隔天才答：题面在旧会话里，作答只取带着原话的那一句
    new = Session(tmp_path / "main-2.jsonl", clock=lambda: 2.0)
    for t in ("早上好", "因为有哈希函数", "记账 14 中饭"):
        new.add_message({"role": "user", "content": t}, raw=t)
    s.append("message", message={"role": "assistant", "content": "x"})
    where = answers.from_log(new, {"session": "main-1.jsonl", "asked_at": start}, "有哈希函数")
    assert where["turns"][0] == "因为有哈希函数" and where["session"] == "main-2.jsonl" and "为什么" in where["question"]


def test_archive_respects_blocked_words_and_forgotten_memories(tmp_path):
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], start=START)
    store = memory.store
    store.set_blocked_keywords(("绝密项目",))
    _spot(store, clock, "s1", "哈希表")
    n = _answer(store, clock, "哈希表", "绝密项目里用过哈希表", "partial", question="绝密项目怎么用？")
    row = answers.need(store, n)
    assert row["question"] == row["answer"] == ""
    n = _answer(store, clock, "哈希表", "靠哈希函数", "partial")
    assert "靠哈希函数" in asyncio.run(gw.command(f"/测验 记录 {n}"))
    memory.unlisted = lambda name: [(3, 5)] if name == "s.jsonl" else []
    assert "彻底忘掉" in answers.show(store, clock, str(n), unlisted=memory.unlisted)


def test_skipped_and_regraded_questions_in_the_summary(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    _spot(store, clock, "s1", "哈希表")
    _spot(store, clock, "s2", "跳表")
    quiz.begin(store, clock, "")
    where = {"session": "s.jsonl", "start": 0, "stop": 5, "turns": ["分桶"], "question": "?"}
    quiz.next_item(store, clock, event_index=0)
    quiz.grade(store, clock, result="incorrect", quote="分桶", where=where)
    answers.fix(store, clock, 1, "correct")
    quiz.next_item(store, clock, event_index=5)
    quiz.grade(store, clock, result="skipped", where=where)
    assert answers.need(store, 2)["event_id"] is None and answers.need(store, 2)["verdict"] == "skipped"
    out = quiz.next_item(store, clock, event_index=9)
    assert "答对" in out and "答错" not in out and "1 题" in out                            # 中途改判过的，按改过的说


def test_pages_show_the_question_and_leave_out_voided_answers(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    _spot(store, clock, "s1", "哈希表")
    n = _answer(store, clock, "哈希表", "分桶", "correct", question="为什么快？")
    e, = profile.spot_detail(store, clock, "s1")["events"]
    assert (e["answer_id"], e["question"], e["quote"]) == (n, "为什么快？", "分桶")
    assert len(kb.spot_detail(store, clock, None, "s1")["events"]) == 1
    answers.fix(store, clock, n, "void")
    assert profile.spot_detail(store, clock, "s1")["events"] == [] == kb.spot_detail(store, clock, None, "s1")["events"]


# ---------------- 旧库补账 ----------------
def _old_library(tmp_path):
    """D93 之前的样子：日志里有题面和作答，库里每次作答多一条后台记的证据，没有存档。"""
    memory, clock = make_memory(tmp_path, start=START)
    store, folder = memory.store, tmp_path / "sessions"
    log = Session(folder / "main-20261212-200000.jsonl", clock=clock.time)
    tool = lambda name: log.add_message({"role": "assistant", "content": "", "tool_calls": [call("c", name)]})
    src = {"source": f"session:{log.path.name}"}
    for sid, title in (("s-hash", "哈希表"), ("s-array", "跳表和链表"), ("s-odd", "对不上的")):
        _spot(store, clock, sid, title)
    before = {}
    for sid, said, result, grade, lvl, drop, again in (
            ("s-hash", HASH_ANSWER, "incorrect", "again", 0, 0, "哈希表靠哈希函数把键映射到桶"),
            ("s-array", "跳表能跳着找，链表只能挨个找", "correct", "good", 1, None, "链表只能挨个找"),
            ("s-odd", "这个我会", "correct", "good", 1, None, "这个我会")):
        tool("quiz_next")
        log.add_message({"role": "assistant", "content": f"说说 {sid}？"})
        clock.advance(minutes=3)
        log.add_message({"role": "user", "content": said}, raw=said)
        tool("quiz_grade")
        clock.advance(seconds=1)
        record_mastery_event(store, clock, spot_id=sid, kind="review", grade=grade, level_evidence=lvl, quote=said[:12], source=f"quiz:{log.path.name}",
                             qtype="recall", hint_level=0, result=result, drop_to=drop)
        before[sid] = _state(store, sid)
        clock.advance(seconds=11)
        record_mastery_event(store, clock, spot_id=sid, kind="raw", grade="good", level_evidence=2, quote=again, **src)
        if sid == "s-hash":
            mc.add_misconception(store, clock, spot_id=sid, text="聊天里的误解", quote=said, source="chat")
            record_mastery_event(store, clock, spot_id="s-array", kind="raw", grade="again", quote="跳表怎么分层我忘了", **src)
    store.db.execute("UPDATE spots SET level = 3 WHERE id = 's-odd'")
    store.db.execute("DROP TABLE IF EXISTS quiz_answers")
    store.db.commit()
    return store, clock, folder, before


def test_old_library_is_backed_up_and_repaired_once(tmp_path):
    store, clock, folder, before = _old_library(tmp_path)
    done = {d["title"]: d for d in answers.repair(store, clock, folder)}
    assert set(done) == {"哈希表", "跳表和链表"} and all(d["voided"] == 1 for d in done.values())
    assert _state(store, "s-hash") == before["s-hash"] and done["哈希表"]["old"]["level"] == 2 and done["哈希表"]["new"]["level"] == 0
    assert _live(store, "s-array") == [("raw", "again"), ("review", "good")]        # 从别的题里说到它的那句不是重复，留着
    assert _state(store, "s-odd")["level"] == 3 and len(_live(store, "s-odd")) == 2     # 分数另有来源的不动
    assert (tmp_path / "memory.db.bak-before-d93").is_file()
    row = answers.need(store, 1)
    assert row["question"] == "说说 s-hash？" and row["answer"] == HASH_ANSWER and row["verdict"] == "incorrect"
    assert store.db.execute("SELECT COUNT(*) FROM quiz_answers").fetchone()[0] == 3
    (tmp_path / "memory.db.bak-before-d93").unlink()
    changes = store.db.total_changes
    assert answers.repair(store, clock, folder) == [] and store.db.total_changes == changes      # 第二次什么都不做
    assert not (tmp_path / "memory.db.bak-before-d93").exists()
    answers.fix(store, clock, 1, "void")
    assert _state(store, "s-hash")["last_review"] is None                                      # 补出来的存档也能改


def test_an_interrupted_repair_is_finished_next_time(tmp_path, monkeypatch):
    store, clock, folder, before = _old_library(tmp_path)
    with monkeypatch.context() as m:
        m.setattr(answers, "save", lambda *a, **kw: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            answers.repair(store, clock, folder)
    assert answers.repair(store, clock, folder) == [] and _state(store, "s-hash") == before["s-hash"]      # 分数上次已经改好，这次只补存档
    assert store.db.execute("SELECT COUNT(*) FROM quiz_answers").fetchone()[0] == 3


def test_repair_without_the_session_log_uses_the_quote(tmp_path):
    store, clock, folder, before = _old_library(tmp_path)
    for p in folder.iterdir():
        p.unlink()
    store.db.execute("UPDATE mastery_events SET quote = ? WHERE spot_id = 's-array' AND kind = 'raw' AND grade = 'good'", ("链表只能",))
    store.db.execute("UPDATE mastery_events SET quote = ? WHERE spot_id = 's-array' AND kind = 'review'", ("跳表能跳着找，链表只能挨个找",))
    assert [d["title"] for d in answers.repair(store, clock, folder)] == ["跳表和链表"]       # 对得上原话的才算重复
    assert "没有存下来" in answers.show(store, clock, "2") and "跳表能跳着找" in answers.show(store, clock, "2")


def test_repair_runs_only_on_the_real_gateway(tmp_path, monkeypatch):
    ran = []
    monkeypatch.setattr(answers, "repair", lambda *a: ran.append(a))
    gw, *_ = make_gateway(tmp_path, [], start=START)
    assert ran == [] and not gw.online
    from myagent.extensions.learning import repair_answers
    from types import SimpleNamespace
    repair_answers(SimpleNamespace(online=True, store=1, clock=2, home=tmp_path))
    assert ran == [(1, 2, tmp_path / "sessions")]
    monkeypatch.setattr(answers, "repair", lambda *a: json.loads("坏的"))
    repair_answers(SimpleNamespace(online=True, store=1, clock=2, home=tmp_path))              # 补不成也不影响启动
