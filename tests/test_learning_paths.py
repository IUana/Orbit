"""D77：路径按要学的内容排步骤、占位知识点、期限直接变成学习目标。全部离线。"""
import asyncio
import json
from datetime import date, datetime

import pytest

from helpers import (FakeLLM, Router, call, make_gateway, make_memory, plan_candidates, profile_overview,
                     safe_write_vault_file, say, select_daily_plan)
from myagent.extensions.learning import goal as learning
from myagent.personal import focus, goals
from myagent.extensions.learning import kb, paths, placeholders, quiz
from myagent.extensions.learning.index import scan_vault
from myagent.extensions.learning.mastery import record_mastery_event, select_review_questions
from myagent.extensions.learning.prereqs import order_by_teaching
from myagent.extensions.learning.spots import commit_spot_preview, list_spot_candidates, propose_spot

START = datetime(2026, 12, 23, 10, 0)          # 周三
ASK = "帮我排一条Redis的学习路线，一天学完，够做课程设计就行"
NAMES = ["Redis 数据结构", "RDB 与 AOF 持久化", "过期与淘汰策略", "缓存穿透与雪崩", "主从与哨兵", "分布式锁"]
REPLY = {"topic": "Redis 基础", "outcome": "课程设计", "steps": [{"name": n, "focus": f"讲清 {n}", "requires": []} for n in NAMES],
         "dropped": ["Redis Cluster"]}


def _plan(store, clock, text=ASK, reply=REPLY, vault=None):
    return asyncio.run(paths.plan_path(FakeLLM(completions=[reply]), store, clock, text, vault_root=vault))


def _sid(store, title):
    return store.db.execute("SELECT id FROM spots WHERE title = ?", (title,)).fetchone()[0]


@pytest.mark.parametrize("text,want", [
    (ASK, (12, 23)), ("三天学会 Redis", (12, 25)), ("用两周弄懂 RLHF", (1, 5)), ("一个月学完操作系统", (1, 21)),
    ("十二天学完", (1, 3)), ("半天过一遍 Redis", (12, 23)), ("明天之前学完 Redis", (12, 24)), ("今天开始，一周学完", (12, 29)),
    ("1月5日前学会 Redis", (1, 5)), ("2027-01-29 之前学完", (1, 29)), ("1/5 前学完", (1, 5)), ("下周五前学会", (1, 1)),
    ("周五前学会", (12, 25)), ("这周学完", (12, 27)), ("月底前学完", (12, 31)), ("3-5天学完 Redis", (12, 27)),
    ("一天两小时，学两周", (1, 5)), ("三周一定要学完", (1, 12)),
    ("我想学 RLHF", None), ("每天 1 小时学 Redis", None), ("一天学两小时 Redis", None), ("学两周了还没懂 Raft", None),
    ("每周三学 Redis", None), ("前两天学了 PPO，想接着学 RLHF", None), ("第一周学什么", None), ("HTTP 1/2 的区别", None),
    ("今天听说了 Raft，想学", None),
    ("一天学完基础，不过不是今天开始，想学的时候再拿一天来学", None), ("需要一天学完。现在不开始，不设截止日期", None),
    ("以后再学，大概两周", None), ("明天开始，三天学完", (12, 26)), ("下周一开始，三天学完", (12, 30)), ("不是今天学，下周五前学完", (1, 1)),
    ("今天学完 Redis，先不学 Cluster", (12, 23)),
])
def test_deadline_is_parsed_by_code(text, want):
    got = paths.parse_deadline(text, START)
    assert (got and (got.month, got.day)) == want


def test_late_start_counts_from_tomorrow():
    night = datetime(2026, 12, 23, 21, 0)
    assert paths.parse_deadline("一天学完 Redis", night) == date(2026, 12, 24)
    assert paths.parse_deadline("今天学完 Redis", night) == date(2026, 12, 23)      # 说了今天就是今天
    assert paths.STEPS_PER_DAY == learning.MAX_CAP
    assert [paths.step_limit(d) for d in (None, 1, 2, 30)] == [8, 6, 10, 10]


def test_empty_library_gets_real_steps_and_placeholders(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    vault.mkdir()
    noisy = {**REPLY, "steps": [{"name": "刷题与自测"}, {"name": ASK}, *REPLY["steps"], {"name": "redis 数据结构"},
                                {"name": "PA_HOME"}, "不是对象", {"name": "事务与 Lua 脚本"}]}
    p = _plan(store, clock, reply=noisy, vault=vault)
    assert [s["title"] for s in p["steps"]] == NAMES                    # 活动、整句话、重复、配置名剔掉；一天最多 6 步
    assert p["dropped"] == ["事务与 Lua 脚本", "Redis Cluster"]
    assert p["goal"] == "Redis 基础" and p["deadline"] == "2026-12-23"
    md = p["markdown"]
    assert "学到：课程设计" in md and "12-23（今天）" in md and "没排进去" in md and "讲清 分布式锁" in md
    assert [a["value"]["action"] for a in p["card"]["elements"][1]["actions"]] == ["accept", "accept_plain", "discard"]
    assert store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 0

    res = paths.commit_path(vault, store, clock, p["preview_id"])
    assert (res["steps"], res["new"], res["next"]) == (6, 6, NAMES[0])
    assert not list(vault.rglob("*.md"))                                # 占位不写文件
    task = paths.find_path(store, "Redis 基础")
    assert [s["title"] for s in paths.path_states(store, clock, task)] == NAMES
    # 没练过的占位：不算到期、知识库页看不到、不占候选；计划里只出现路径的下一步
    assert select_review_questions(store, clock) == [] and list_spot_candidates(store) == []
    assert kb.overview(store, clock, vault)["spots"] == [] and kb.graph(store)["nodes"] == []
    items = [c for c in plan_candidates(store, clock) if c["kind"] in ("review_spot", "path_step")]
    assert [(c["kind"], c["ref_id"]) for c in items] == [("path_step", _sid(store, NAMES[0]))]
    assert "还没学过" in items[0]["detail"]
    study = profile_overview(store, clock, plan=plan_candidates(store, clock))["study"]
    assert study["groups"][0]["spots"][0]["focus"] == "讲清 " + NAMES[0] and study["groups"][0]["spots"][0]["note"] is False
    assert [s["state"] for s in study["groups"][0]["spots"]] == ["new"] * 6 and study["suggestion"]["kind"] == "learn"
    # 手写笔记里碰巧出现同一个词，不能算学过
    (vault / "随手记.md").write_text("今天听说了分布式锁", encoding="utf-8")
    scan_vault(vault, store, clock)
    assert store.db.execute("SELECT COUNT(*) FROM mastery_events").fetchone()[0] == 0
    assert len(paths.path_states(store, clock, task)) == 6               # 路径在用，夜间不清


LATER = "帮我排一条Redis的学习路线，一天学完基础，够做课程设计就行，不过不是今天开始，想学的时候再拿一天来学"


def test_later_keeps_the_amount_but_sets_no_deadline(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    assert paths.parse_schedule(LATER, START) == (None, 1)
    assert paths.parse_schedule("三天学完 Redis", START, no_deadline=True) == (None, 3)
    assert paths.parse_schedule("下周一开始，三天学完", START) == (date(2026, 12, 30), 3)
    long = {**REPLY, "steps": [*REPLY["steps"], {"name": "事务与 Lua 脚本"}]}
    p = _plan(store, clock, LATER, long)
    assert len(p["steps"]) == 6 and p["deadline"] is None and "约 1 天" in p["markdown"] and "期限**" not in p["markdown"]
    assert [a["value"]["action"] for a in p["card"]["elements"][1]["actions"]] == ["accept", "discard"]
    res = paths.commit_path(None, store, clock, p["preview_id"])
    assert "没有设期限" in paths.describe_commit(res) and goals.live_goals(store, "learning") == []
    # D100：他说了“想学的时候再学”，早报就不拿它催；放进清单、或者开始练了，才排进来
    shown = lambda: [c["title"] for c in plan_candidates(store, clock) if c["kind"] == "path_step"]
    assert shown() == []
    focus.change(store, clock, text="学 Redis", level="side")
    assert len(shown()) == 1
    focus.undo(store, clock)
    assert shown() == []
    clock.advance(days=1)
    with store.db:
        store.db.execute("UPDATE spots SET last_review = ? WHERE id = ?", (clock.time(), _sid(store, NAMES[0])))
    assert len(shown()) == 1


def test_retry_in_one_turn_sends_one_card_and_reconfirm_replaces(tmp_path):
    async def scenario():
        second = {**REPLY, "topic": "Redis 入门", "steps": [{"name": "Redis 数据类型"}, *REPLY["steps"][1:]]}   # 重试时名字略有出入
        kafka = {"topic": "Kafka", "steps": [{"name": "分区与副本"}, {"name": "消费者组"}]}
        gw, llm, memory, clock, channels = make_gateway(tmp_path, [
            {"content": "", "tool_calls": [call("a", "learn_path", goal=LATER)]},
            {"content": "", "tool_calls": [call("b", "learn_path", goal=LATER, no_deadline=True)]},
            {"content": "", "tool_calls": [call("c", "learn_path", goal="还想学 Kafka")]}, "排好了",
        ], Router(path=[REPLY, second, kafka, REPLY]), start=START)
        store, sent = memory.store, []

        async def send_card(card, text_fallback=""):
            sent.append(card)
        channels["fake"].send_card = send_card
        await say(gw, LATER)
        assert [c["header"]["title"]["content"] for c in sent] == ["学习路径预览：Redis 入门", "学习路径预览：Kafka"]
        rows = [json.loads(r[0]) for r in store.db.execute("SELECT value FROM kv WHERE key LIKE 'path_preview:%' ORDER BY rowid")]
        assert [r["status"] for r in rows] == ["superseded", "pending", "pending"]
        old = gw.on_card_action({"kind": "path_preview", "preview_id": rows[0]["preview_id"], "action": "accept"})
        assert "取代" in paths.describe_commit(old)
        first = gw.on_card_action({"kind": "path_preview", "preview_id": rows[1]["preview_id"], "action": "accept"})
        sid = paths.path_states(store, clock, paths.get_task(store, first["id"]))[1]["id"]
        record_mastery_event(store, clock, spot_id=sid, kind="review", grade="easy", level_evidence=2)

        # 真要学的那天：给这条路径定今天的截止日，每天上限按“一天学完”放宽，不会晚上再问排不开
        g = goals.propose(store, clock, template="learning", title="Redis", path_id=first["id"], deadline="2026-12-23")
        gid = goals.commit(store, clock, g["preview_id"])["id"]
        assert not learning.status(store, clock, goals.get_goal(store, gid))["overloaded"]

        # 再规划同一主题：卡片写明替换；确认后旧路径和目标关掉，作答记录还在
        p = await paths.plan_path(memory.llm, store, clock, ASK)
        assert p["replaces"] == first["id"] and "替换它" in p["markdown"]
        res = gw.on_card_action({"kind": "path_preview", "preview_id": p["preview_id"], "action": "accept"})
        assert res["replaced"] == first["id"] and "替换了原来的" in paths.describe_commit(res)
        assert [t["goal"] for t in paths.active_paths(store)].count("Redis 基础") == 1 and len(paths.active_paths(store)) == 1
        assert [x["id"] for x in goals.live_goals(store, "learning")] == [res["goal_id"]]
        assert paths.path_states(store, clock, paths.get_task(store, res["id"]))[1]["level"] == 2

    asyncio.run(scenario())


def test_zero_steps_is_an_error_not_an_empty_path(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    for reply in ({"steps": []}, {"steps": [{"name": "刷题"}]}, {"steps": None}, []):
        with pytest.raises(ValueError, match="没排出"):
            _plan(memory.store, clock, reply=reply)
    assert memory.store.db.execute("SELECT COUNT(*) FROM kv WHERE key LIKE 'path_preview:%'").fetchone()[0] == 0


def test_quiz_on_placeholder_then_settle_keeps_progress(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    vault.mkdir()
    paths.commit_path(vault, store, clock, _plan(store, clock, vault=vault)["preview_id"])
    sid = _sid(store, NAMES[1])
    # 名字完全一致的步骤先于“互相包含”的路径；整条路径也能考
    assert [i["spot_id"] for i in quiz.select_items(store, clock, NAMES[1])[1]] == [sid]
    assert len(quiz.select_items(store, clock, "Redis 基础")[1]) == 5
    assert quiz._definition(store, sid, vault) == "（还没有笔记）这一步要学到：讲清 " + NAMES[1]
    record_mastery_event(store, clock, spot_id=sid, kind="review", grade="easy", level_evidence=2)
    assert list_spot_candidates(store) == [NAMES[1]]                    # 学会了、还没有笔记 → 晚间的候选概念
    # 沉淀时模型换了标题：仍写到原来那一步上，作答记录接着算
    llm = FakeLLM(completions=[{"title": "Redis 持久化机制", "definition": "RDB 是快照，AOF 是日志。"}])
    prev = asyncio.run(propose_spot(llm, store, clock, concept=NAMES[1], vault_root=vault))
    assert (prev["spot_id"], prev["title"], prev["op"]) == (sid, NAMES[1], "NEW")
    assert commit_spot_preview(vault, store, clock, prev["preview_id"])["written"]
    scan_vault(vault, store, clock)
    row = store.db.execute("SELECT id, level, path FROM spots WHERE title = ?", (NAMES[1],)).fetchall()
    assert [tuple(r) for r in row] == [(sid, 2, f"Spots/{NAMES[1]}.md")]
    assert "Redis 持久化机制" in (vault / "Spots" / f"{NAMES[1]}.md").read_text(encoding="utf-8")
    assert list_spot_candidates(store) == [] and [s["title"] for s in kb.overview(store, clock, vault)["spots"]] == [NAMES[1]]


def test_user_note_or_late_preview_claims_placeholder(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    vault.mkdir()
    llm = FakeLLM(completions=[{"title": NAMES[2], "definition": "x"}])
    early = asyncio.run(propose_spot(llm, store, clock, concept=NAMES[2], vault_root=vault))      # 先出沉淀预览，后确认路径
    paths.commit_path(vault, store, clock, _plan(store, clock, vault=vault)["preview_id"])
    commit_spot_preview(vault, store, clock, early["preview_id"])
    (vault / "Spots").mkdir(exist_ok=True)
    (vault / "Spots" / f"{NAMES[0]}.md").write_text("我自己写的", encoding="utf-8")
    want = {n: _sid(store, n) for n in NAMES}
    scan_vault(vault, store, clock)
    assert store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 6
    noted = {r["title"]: r["id"] for r in store.db.execute("SELECT id, title FROM spots WHERE path IS NOT NULL")}
    assert noted == {n: want[n] for n in (NAMES[0], NAMES[2])}


def test_prune_only_drops_unused_placeholders(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    res = paths.commit_path(None, store, clock, _plan(store, clock)["preview_id"])
    assert placeholders.prune(store) == 0
    record_mastery_event(store, clock, spot_id=_sid(store, NAMES[0]), kind="review", grade="good", level_evidence=1)
    from myagent.personal.tasks import set_status
    set_status(store, clock, res["id"], "closed")
    assert placeholders.prune(store) == 5
    assert [r[0] for r in store.db.execute("SELECT title FROM spots")] == [NAMES[0]]       # 练过的留着


def test_deadline_becomes_learning_goal_via_gateway(tmp_path):
    async def scenario():
        gw, _, memory, clock, channels = make_gateway(tmp_path, [], Router(path=[REPLY, REPLY, REPLY]), start=START)
        store = memory.store
        await gw.command(f"/路径 {ASK}")
        pid = store.db.execute("SELECT key FROM kv WHERE key LIKE 'path_preview:%'").fetchone()[0].split(":")[1]
        res = gw.on_card_action({"kind": "path_preview", "preview_id": pid, "action": "accept"})
        text = paths.describe_commit(res)
        assert "6 步" in text and "学习目标" in text and "今天排了 6 步" in text and NAMES[0] in text
        g = goals.get_goal(store, res["goal_id"])
        st = learning.status(store, clock, g)
        assert g["constraints"]["daily_cap"] == 6 and len(st["today"]) == 6 and not st["overloaded"]
        assert g["goal"] == "Redis 基础"
        plan = select_daily_plan(store, clock)
        assert [c["kind"] for c in plan] == ["goal_step"] * 3 and NAMES[5] in plan[0]["detail"]    # 第 4–6 步也看得到
        over = gw.ext.page("tasks")["paths"][0]
        assert over["total"] == 6 and not any(s["seen"] for s in over["steps"])
        again = gw.on_card_action({"kind": "path_preview", "preview_id": pid, "action": "accept"})
        assert paths.describe_commit(again) == "这份路径预览已经确认过了。"

        # 只要路径 / 目标满了：路径照存，不建目标
        async def new():
            before = {r[0] for r in store.db.execute("SELECT key FROM kv WHERE key LIKE 'path_preview:%'")}
            await gw.command(f"/路径 {ASK}")
            return ({r[0] for r in store.db.execute("SELECT key FROM kv WHERE key LIKE 'path_preview:%'")} - before).pop().split(":")[1]
        assert "学习目标" not in await gw.command(f"/路径 confirm {await new()} 不设期限")
        late = await new()
        clock.advance(days=1)
        out = await gw.command(f"/路径 confirm {late}")
        assert "已存为学习路径" in out and "没有按期限建学习目标" in out and "已经过了" in out
        # 同主题只留最后确认的那条，旧路径的目标跟着关掉
        assert goals.live_goals(store, "learning") == [] and len(paths.active_paths(store)) == 1

    asyncio.run(scenario())


def test_curated_unmet_prereqs_are_added_and_target_goes_last(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    for sid, title, req in (("a", "概率论", ""), ("b", "KL 散度", 'requires: ["[[概率论]]"]\n'), ("c", "RLHF", "")):
        safe_write_vault_file(vault, store, f"Spots/{title}.md", f"---\nid: {sid}\n{req}---\n\n# {title}\n", note_id=sid,
                              kind="spot", title=title, clock=clock)
    scan_vault(vault, store, clock)
    p = _plan(store, clock, "我想学 RLHF", {"topic": "RLHF", "steps": [{"name": "RLHF"}, {"name": "KL 散度"}, {"name": "奖励模型"}]}, vault)
    assert [s["title"] for s in p["steps"]] == ["概率论", "KL 散度", "奖励模型", "RLHF"] and p["target_id"] == "c"
    assert p["deadline"] is None and p["inferred"] == []
    assert order_by_teaching(["x", "y", "z"], [("x", "y"), ("y", "x"), ("x", "z")]) == ["z", "x", "y"]     # 环不影响排序


def test_legacy_card_and_empty_path_still_work(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    store.kv_set("path_preview:lpv-old", {"preview_id": "lpv-old", "goal": ASK, "target_id": None, "steps": [], "missing": ["数组"],
                                          "inferred": [], "used_model": True, "status": "pending"})
    with pytest.raises(ValueError, match="没有可学的步骤"):
        paths.commit_path(None, store, clock, "lpv-old")
    from myagent.personal.tasks import create_task
    old = create_task(store, clock, kind="path", goal=ASK, space="study", status="active", steps=[])
    assert f"/task close {old['id']}" in paths.format_paths(store, clock)
    paths.commit_path(None, store, clock, _plan(store, clock)["preview_id"])
    assert paths.find_path(store, "Redis")["goal"] == "Redis 基础"        # 旧的空路径不挡住新路径
