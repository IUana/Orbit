"""D73 第三阶段：学习目标（包住路径、按剩余天数分摊、落后重排、晚间询问、迁移题验收、每周检查）。全部离线。"""
import asyncio
from datetime import datetime

from helpers import make_gateway, make_memory
from myagent.personal import goals, learning, research
from myagent.personal.daily.checkin import compose_evening_checkin
from myagent.personal.daily.planner import select_daily_plan
from myagent.personal.tasks import create_task, get_task
from myagent.personal.vault import quiz

START = datetime(2026, 12, 16, 10, 0)          # 周三
STEPS = ["线性代数", "概率论", "策略梯度", "PPO", "奖励模型", "RLHF"]


def _spot(store, clock, sid, title, ok=False):
    now = clock.time()
    with store.db:
        store.db.execute("INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, last_seen, lapses,"
                         " importance, created_at) VALUES (?, ?, ?, ?, 30.0, ?, NULL, ?, 0, 1.0, ?)",
                         (sid, title, f"Spots/{title}.md", 2 if ok else 0, now if ok else None, now, now))


def _pass(store, clock, *sids):
    with store.db:
        for sid in sids:
            store.db.execute("UPDATE spots SET level = 2, half_life_days = 30.0, last_review = ? WHERE id = ?",
                             (clock.time(), sid))


def _setup(store, clock, deadline="2026-12-18"):
    for i, t in enumerate(STEPS):
        _spot(store, clock, f"s{i}", t)
    path = create_task(store, clock, kind="path", goal="RLHF", space="study", status="active",
                       steps=[f"s{i}" for i in range(len(STEPS))], constraints={"target_id": "s5"},
                       expires_at=clock.time() + 30 * 86400)
    res = goals.propose(store, clock, template="learning", title="弄懂 RLHF", path_id=path["id"], deadline=deadline)
    g = goals.get_goal(store, goals.commit(store, clock, res["preview_id"])["id"])
    return path, g


def test_quota_behind_overload_and_adjustments(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    path, g = _setup(store, clock)
    assert get_task(store, path["id"])["expires_at"] is None              # 路径的 TTL 询问交给目标的截止日
    st = learning.status(store, clock, g)
    assert (st["days_left"], st["quota"], len(st["today"]), st["overloaded"], st["behind"]) == (3, 2, 2, False, 0)
    assert [s["title"] for s in st["today"]] == ["线性代数", "概率论"]          # 按路径顺序
    _pass(store, clock, "s0")
    clock.set(datetime(2026, 12, 18, 10, 0))                                 # 截止日当天，只做了 1 步
    st = learning.status(store, clock, g)
    assert st["days_left"] == 1 and st["quota"] == 5 and st["overloaded"] and len(st["today"]) == 3
    assert st["behind"] == 3                                                  # 按时推进应完成 4 步
    ask = learning.evening_section(store, clock)
    assert "每天要 5 步" in ask and f"/目标 deadline {g['id']}" in ask and f"/目标 cap {g['id']}" in ask
    g = learning.set_cap(store, clock, g["id"], 5)
    assert not learning.status(store, clock, g)["overloaded"] and learning.evening_section(store, clock) is None
    g, title = learning.skip_step(store, clock, g["id"], "奖励")
    assert title == "奖励模型" and learning.status(store, clock, g)["total"] == 5
    g = learning.extend(store, clock, g["id"], datetime(2026, 12, 25, 23, 59, tzinfo=clock.now().tzinfo).timestamp())
    st = learning.status(store, clock, g)
    assert st["days_left"] == 8 and st["quota"] == 1
    clock.set(datetime(2026, 12, 26, 9, 0))                                   # 过了截止日还没学完
    assert learning.status(store, clock, g)["overdue"] and "已过截止日" in learning.evening_section(store, clock)


def test_plan_spreads_goal_steps_and_leaves_plain_paths_alone(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    path, g = _setup(store, clock)
    _spot(store, clock, "x0", "KL 散度")
    create_task(store, clock, kind="path", goal="信息论", space="study", status="active", steps=["x0"])
    plan = select_daily_plan(store, clock, free_info={"free_hours": 8, "max_block_hours": 3})
    kinds = [(p["kind"], p["ref_id"]) for p in plan]
    assert ("goal_step", "s0") in kinds and ("goal_step", "s1") in kinds
    assert ("path_step", "s0") not in kinds                                  # 被目标接管的路径不再单独给“下一步”
    assert ("review_spot", "s2") not in kinds                                # 排在以后几天的步骤不提前当复习塞进来
    assert "今天 2 步" in plan[0]["detail"] + plan[1]["detail"]
    goals.pause(store, clock, g["id"])                                       # 暂停：路径照普通路径处理
    plan = select_daily_plan(store, clock, free_info={"free_hours": 8, "max_block_hours": 3})
    kinds = [(p["kind"], p["ref_id"]) for p in plan]
    assert not any(k == "goal_step" for k, _ in kinds) and ("review_spot", "s2") in kinds


def test_acceptance_needs_transfer_without_hints(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    path, g = _setup(store, clock)
    _pass(store, clock, *[f"s{i}" for i in range(len(STEPS) - 1)])
    st = quiz.begin(store, clock, "弄懂 RLHF")
    assert "验收" not in st["scope"]                                         # 还有一步没达标：照常考路径
    quiz.cancel(store)
    _pass(store, clock, "s5")
    plan = select_daily_plan(store, clock, free_info={"free_hours": 8, "max_block_hours": 3})
    assert plan[0]["kind"] == "goal_accept" and "/测验" in plan[0]["detail"]
    st = quiz.begin(store, clock, "弄懂 RLHF")
    assert st["scope"] == "学习目标「弄懂 RLHF」验收" and st["n"] == 1
    text = quiz.next_item(store, clock, event_index=0)
    assert "题型：迁移" in text and "RLHF" in text and "验收题" in text
    quiz.hint(store)
    out = quiz.grade(store, clock, result="correct", quote="换到对话安全场景也一样", user_turns=["换到对话安全场景也一样"])
    assert "用了提示，不算通过" in out and goals.get_goal(store, g["id"])["status"] == "active"
    quiz.next_item(store, clock, event_index=1)                               # 结束这次测验
    st = quiz.begin(store, clock, "RLHF")                                    # 用路径名也能找到验收
    quiz.next_item(store, clock, event_index=2)
    out = quiz.grade(store, clock, result="correct", quote="奖励模型换成规则打分也适用", user_turns=["奖励模型换成规则打分也适用"])
    assert "验收通过" in out
    g = goals.get_goal(store, g["id"])
    assert g["status"] == "done" and g["constraints"]["passed_at"] and get_task(store, path["id"])["status"] == "done"
    assert learning.plan_items(store, clock) == ([], set(), set())


def test_weekly_digest_goes_to_brief_and_evening_asks(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [], start=START)
    store = memory.store
    path, g = _setup(store, clock, deadline="2026-12-17")
    learning.run_weekly(store, clock)
    secs = research.brief_sections(store)
    assert len(secs["digests"]) == 1 and "弄懂 RLHF · 本周检查" in secs["digests"][0]
    assert "每天 3 步" in secs["digests"][0]
    assert "0/6 步达标" in goals.format_goals(store, clock)
    clock.set(datetime(2026, 12, 17, 21, 30))
    checkin = asyncio.run(compose_evening_checkin(store, None, clock))
    assert "学习目标排不开了" in checkin["text"] and "每天要 6 步" in checkin["text"]


def test_goals_page_overview_detail_and_buttons(tmp_path):
    """D73 ⑰ 桌面端目标页的协议：列表、详情（科研 / 学习两种）、按钮走同一个 Action。"""
    from test_research import PAPERS, _decision, _pool, judge
    from myagent.llm import FakeLLM
    vault = tmp_path / "vault"
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [], vault=vault, start=START)
    store = memory.store
    gw.quarantine_llm = FakeLLM(completions=judge)
    for t, a in PAPERS.items():
        _pool(store, t, a)
    _decision(store, clock)
    path, lg = _setup(store, clock)
    res = goals.propose(store, clock, template="research", title="LLM 隐私泄露",
                        keywords=["PII", "membership inference", "memorization"], focus="novelty")
    asyncio.run(gw.command(f"/目标 confirm {res['preview_id']}"))
    rg = next(g for g in goals.live_goals(store, "research"))
    asyncio.run(gw.run_goal_tracking("weekly"))
    req = lambda m: asyncio.run(gw.goals_request(m))
    ov = req({"type": "goals_overview", "req": 3})
    assert ov["req"] == 3 and {g["template"] for g in ov["goals"]} == {"research", "learning"}
    r = next(g for g in ov["goals"] if g["template"] == "research")
    assert r["pending_alerts"] == 2 and r["papers"] == 3
    d = req({"type": "goal_detail", "id": rg["id"]})
    assert d["card"]["path"] == "Research/LLM 隐私泄露.md" and [s["label"] for s in d["card"]["sections"]][0] == "当前问题"
    assert len(d["papers"]) == 3 and {a["status"] for a in d["alerts"]} == {"pending"}
    assert d["decisions"][0]["conclusion"] == "先不做 PII 基准" and d["runs"][0]["judged"] == 3 and d["week"]["runs"] == 1
    d = req({"type": "goal_detail", "id": lg["id"]})
    assert d["progress"]["total"] == 6 and sum(s["today"] for s in d["steps"]) == 2
    out = req({"type": "goal_action", "id": rg["id"], "action": "pause"})
    assert out["type"] == "goal_result" and "已暂停" in out["text"]
    assert next(g for g in out["goals"] if g["id"] == rg["id"])["status"] == "paused"
    out = req({"type": "goal_action", "id": lg["id"], "action": "level", "level": "suggest"})
    assert "仅建议" in out["text"]
    gw.set_permission("只读")
    assert req({"type": "goal_detail", "id": rg["id"]})["effective_label"] == "仅建议"
    assert req({"type": "goal_action", "id": rg["id"], "action": "delete"})["type"] == "error"
    assert req({"type": "goal_detail", "id": "nope"})["type"] == "error"


def test_adjust_commands_and_tool_levels(tmp_path):
    gw, llm, memory, clock, chans = make_gateway(tmp_path, [], start=START)
    store = memory.store
    path, g = _setup(store, clock)
    for name in ("goal_deadline", "goal_cap", "goal_skip"):                  # 改计划：模型调要用户确认（D73 ⑩）
        assert gw.autonomy.level(gw.tools[name], None, "main")[0] == "confirm"
    assert "每天最多排 4 步" in asyncio.run(gw.command(f"/目标 cap {g['id']} 4"))
    assert "1–6" in asyncio.run(gw.command(f"/目标 cap {g['id']} 9"))
    assert "「策略梯度」不再算进" in asyncio.run(gw.command(f"/目标 skip {g['id']} 策略梯度"))
    assert "2026-12-31" in asyncio.run(gw.command(f"/目标 deadline {g['id']} 2026-12-31"))
    assert "YYYY-MM-DD" in asyncio.run(gw.command(f"/目标 deadline {g['id']} 下周"))
    st = learning.status(store, clock, goals.get_goal(store, g["id"]))
    assert st["total"] == 5 and st["cap"] == 4 and st["days_left"] == 16
