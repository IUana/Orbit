"""D95：开始一条学习路径之前先摸底。用户挑步骤，每步一道解释题，答对的不用学，答错的不记分。全部离线。"""
import asyncio
import json
from datetime import datetime

import pytest

from helpers import Router, call, make_gateway, make_memory, say
from myagent.extensions.learning import answers, paths, probe, profile, quiz
from myagent.extensions.learning import goal as learning
from myagent.extensions.learning import misconceptions as mc
from myagent.extensions.learning.mastery import STATE, record_mastery_event, replay
from myagent.extensions.learning.prereqs import spot_state
from myagent.personal.goals import live_goals
from myagent.personal.tasks import create_task

START = datetime(2026, 12, 23, 10, 0)
NAMES = ["镜像与容器", "HTTP/2 端口映射", "数据卷", "编排文件"]
REPLY = {"topic": "容器入门", "outcome": "", "steps": [{"name": n, "focus": f"讲清 {n}", "requires": []} for n in NAMES], "dropped": []}
GOOD = "镜像是只读的模板，容器是它跑起来的实例，上面多一层可写的"


def _path(store, clock):
    from myagent.extensions.learning import placeholders
    ids = [placeholders.ensure(store, clock, n) for n in NAMES]
    return create_task(store, clock, kind="path", goal="容器入门", space="study", steps=ids, constraints={"focus": {}}, status="active"), ids


def _answer(store, clock, said, result, misconception=""):
    return quiz.grade(store, clock, result=result, quote=said, misconception=misconception,
                      where={"session": "s.jsonl", "start": 0, "stop": 9, "turns": [said], "question": "说说看？"})


def test_pick_reads_what_people_actually_say():
    rows = [{"no": i, "id": f"s{i}", "title": t} for i, t in enumerate(NAMES, 1)]
    got = lambda said: [r["no"] for r in probe.pick(said, rows)]
    assert got("1、3 会") == [1, 3] and got("第1步和第4步") == [1, 4] and got("1-3") == [1, 2, 3] and got("2到4会") == [2, 3, 4]
    assert got("都测") == got("全部") == got("都会") == [1, 2, 3, 4] and got("除了2都会") == [1, 3, 4]
    assert got("数据卷我会") == [3] and got("http/2 端口映射") == [2]            # 名字里的 2 不当编号
    for bad in ("都不会", "嗯", "", "9"):
        with pytest.raises(ValueError, match="镜像与容器"):                      # 报错里带着能选的清单
            got(bad)


def test_only_an_unaided_right_answer_counts_and_it_lasts_a_week(tmp_path):
    memory, clock = make_memory(tmp_path, None, start=START)
    store = memory.store
    path, ids = _path(store, clock)
    res = probe.begin(store, clock, "", "1、2、3", session_name="s.jsonl")
    assert res["n"] == 3 and "第 1/3 题：概念「镜像与容器」，题型：解释" in res["guide"]      # 第一题直接带上，不从复述题考起
    out = _answer(store, clock, GOOD, "correct")
    assert "本来就会" in out and "第 2/3 题：概念「HTTP/2 端口映射」" in out and "quiz_next" not in out      # 判分时带上下一题
    assert quiz.next_item(store, clock, event_index=99).startswith("第 2/3 题") and quiz.open_question(store)["asked_at"] == 9      # 多调一次也不往前走
    out = _answer(store, clock, "数据卷存在镜像里，删了容器就没了", "incorrect", misconception="数据卷存在镜像里")
    assert "先不展开讲" in out and "正面纠正" not in out
    end = _answer(store, clock, "大概是挂个目录吧", "partial")
    assert "考了 3 步" in end and "本来就会的有 1 步：镜像与容器" in end and "还要学 3 步，从「HTTP/2 端口映射」开始" in end
    assert not quiz.has_active_quiz(store)

    first, second, third = (spot_state(store, clock, i) for i in ids[:3])
    assert first["ok"] and first["level"] == 2 and first["half_life_days"] == 14
    for s in (second, third):                                                   # 还没学，答不上来不算忘
        assert s["last_review"] is None and s["lapses"] == 0 and s["level"] == 0
    assert mc.list_for_spot(store, ids[1])[0]["status"] == "active"              # 没当场讲，不能算“已纠正”
    assert [r["probe"] for r in answers._rows(store)] == [1, 1, 1]                # 作答都存了档
    clock.advance(days=7)
    assert spot_state(store, clock, ids[0])["ok"]
    clock.advance(days=1)
    assert not spot_state(store, clock, ids[0])["ok"]                             # 约 7 天后该复习
    assert replay(store, ids[0]) == {k: dict(store.db.execute("SELECT * FROM spots WHERE id = ?", (ids[0],)).fetchone())[k] for k in STATE}


def test_regrading_a_probe_answer_keeps_probe_rules(tmp_path):
    memory, clock = make_memory(tmp_path, None, start=START)
    store = memory.store
    _, ids = _path(store, clock)
    probe.begin(store, clock, "容器入门", "1 2", session_name="s.jsonl")
    _answer(store, clock, GOOD, "correct")
    _answer(store, clock, "端口映射是把主机端口转给容器端口", "partial")
    answers.fix(store, clock, 1, "incorrect", "要点错了")
    s = spot_state(store, clock, ids[0])
    assert s["level"] == 0 and s["last_review"] is None and s["lapses"] == 0       # 改成答错 = 没考过，不是忘了
    answers.fix(store, clock, 2, "correct", "其实讲全了")
    s = spot_state(store, clock, ids[1])
    assert s["ok"] and s["half_life_days"] == 14
    answers.fix(store, clock, 1, "restore")
    assert spot_state(store, clock, ids[0])["half_life_days"] == 14
    assert "摸底" in answers.show(store, clock) and profile.spot_detail(store, clock, ids[0])["events"][0]["probe"]


def test_old_archive_table_gets_the_new_column(tmp_path):
    memory, _ = make_memory(tmp_path, None, start=START)
    db = memory.store.db
    db.execute("DROP TABLE IF EXISTS quiz_answers")
    db.execute(answers.SCHEMA.replace(", probe INTEGER NOT NULL DEFAULT 0", ""))
    db.execute("INSERT INTO quiz_answers(spot_id, qtype, graded_ts, result, verdict) VALUES('s', 'recall', 1, 'correct', 'correct')")
    answers.ensure(memory.store)
    answers.ensure(memory.store)
    assert [r["probe"] for r in answers._rows(memory.store)] == [0]


def test_practised_steps_are_left_to_the_ordinary_quiz(tmp_path):
    memory, clock = make_memory(tmp_path, None, start=START)
    store = memory.store
    path, ids = _path(store, clock)
    with pytest.raises(ValueError, match="没有叫「操作系统」"):
        probe.need_path(store, "操作系统")
    record_mastery_event(store, clock, spot_id=ids[0], kind="review", grade="again", qtype="recall", result="incorrect", hint_level=0)
    assert [r["no"] for r in probe.steps(store, clock, path)] == [2, 3, 4]         # 编号还是路径里的编号
    with pytest.raises(ValueError, match="第 1 步不能摸底"):
        probe.begin(store, clock, "", "1")
    for sid in ids[1:]:
        record_mastery_event(store, clock, spot_id=sid, kind="review", grade="good", level_evidence=2, qtype="explain", result="correct", hint_level=0)
    assert probe.offer(store, clock, path["id"]) is None
    with pytest.raises(ValueError, match="都练过了"):
        probe.ask(store, clock, "", "s")


def test_from_the_card_to_the_result(tmp_path):
    """确认路径 → 卡片 → 点了列清单（不调模型）→ 回编号 → 一题题考 → 截止日按剩下的步骤重算。"""
    async def scenario():
        use = lambda i, name, **kw: {"tool_calls": [call(f"c{i}", name, **kw)]}
        script = [use(1, "path_probe", path="容器入门", steps="1"), "镜像和容器是什么关系？",
                  use(3, "quiz_grade", result="correct", quote="镜像是只读的模板"), "第 1 步不用学了。"]
        gw, llm, memory, clock, channels = make_gateway(tmp_path, script, Router(path=[REPLY]), start=START)
        store, ch = memory.store, channels["fake"]
        await gw.command("/路径 三天学会容器入门")
        pid = store.db.execute("SELECT key FROM kv WHERE key LIKE 'path_preview:%'").fetchone()[0].split(":")[1]
        gw.on_card_action({"kind": "path_preview", "preview_id": pid, "action": "accept"}, "fake")
        for _ in range(3):
            await asyncio.sleep(0)
        shown = json.dumps(ch.cards[-1], ensure_ascii=False)
        assert "先测测哪些已经会了" in shown and "4 步还没学过" in shown
        button = ch.cards[-1]["elements"][-1]["actions"][0]["value"]
        assert gw.on_card_action(button, "fake")["text"] == "好，开始：/路径 摸底 容器入门"
        await gw.handle(gw.inbox.get_nowait())
        assert "1. 镜像与容器" in ch.replies[-1] and "回编号" in ch.replies[-1] and not llm.seen

        await say(gw, "1 会")
        first = json.dumps(llm.seen[0], ensure_ascii=False)
        assert "<path_probe>" in first and "2. HTTP/2 端口映射" in first           # 清单不在会话里，编号的意思由代码带上
        await say(gw, GOOD)
        assert json.dumps(llm.seen[-1], ensure_ascii=False).count("<path_probe>") == 1          # 开始考了就不再带
        tools = [e["message"]["content"] for e in gw.main_agent().session.events if e["type"] == "message" and e["message"]["role"] == "tool"]
        assert "【摸底 开始】" in tools[0] and "还要学 3 步" in tools[-1] and "离截止日还有 3 天，每天约 1 步" in tools[-1]
        g = live_goals(store, "learning")[0]
        assert learning.status(store, clock, g)["done"] == 1
        assert "都练过" not in await gw.command("/路径 摸底 容器入门 2-3")
        assert [i["title"] for i in store.kv_get(quiz.KEY)["items"]] == NAMES[1:3]
        assert "摸底先到这里" in await gw.command("/测验 cancel")
        assert paths.progress(store, clock)[0]["done"] == 1
    asyncio.run(scenario())


def test_no_hints_and_the_list_is_forgotten_after_a_while(tmp_path):
    memory, clock = make_memory(tmp_path, None, start=START)
    store = memory.store
    path, _ = _path(store, clock)
    probe.begin(store, clock, "", "全部")
    assert "摸底不给提示" in quiz.hint(store) and quiz.open_question(store)["hints"] == 0
    quiz.cancel(store, clock)
    probe.ask(store, clock, "", "s.jsonl")
    assert probe.reminder(store, clock, "别的会话") == "" and store.kv_get(probe.ASK) is None
    probe.ask(store, clock, "", "s.jsonl")
    assert [bool(probe.reminder(store, clock, "s.jsonl")) for _ in range(4)] == [True, True, True, False]
    probe.ask(store, clock, "", "s.jsonl")
    clock.advance(hours=2)
    assert probe.reminder(store, clock, "s.jsonl") == ""
    assert probe.split("容器入门 1、3", store) == ("容器入门", "1、3") and probe.split("容器入门", store) == ("容器入门", "")
    assert probe.split("都测", store) == ("", "都测")
