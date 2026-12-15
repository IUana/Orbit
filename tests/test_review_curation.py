"""每日复习防污染专项测试：真实污染样本、领域锚定、候选收件箱、全读路径收口与 /graph 清理命令。"""
import asyncio

from myagent.llm import FakeLLM
from myagent.personal.daily.checkin import compose_evening_checkin
from myagent.personal.daily.planner import select_daily_plan
from myagent.personal.vault.questions import add_question, list_shelved_questions
from myagent.personal.vault.spots import list_spot_candidates, recall_spots_block
from helpers import Router, make_gateway, make_memory


def test_graph_list_prune_and_manual_dismiss_end_to_end(tmp_path):
    """覆盖用户反馈的全部真实污染样本：/graph list 巡检、/graph prune 清脏、/graph rm 手工永久忽略。"""
    gw, _, memory, clock, _ = make_gateway(tmp_path, [])
    store = memory.store
    now = clock.time()

    with store.db:
        for name, mastery in [
            ("笔记工具可读范围(PA_NOTES_ROOTS)", 0.1),
            ("文件读取逐次审批", 0.1),
            ("cron提醒", 0.15),
            ("PA_HOME", 0.1),
            ("conda", 0.1),
            ("Requirement Breakdown", 0.2),
            ("Dual LLM", 0.3),
        ]:
            store.db.execute("INSERT INTO concepts(name, mastery, last_seen) VALUES (?, ?, ?)", (name, mastery, now))

    # 1. /graph list 能清晰区分正式复习池和旧概念表里的脏条目
    inv = asyncio.run(gw.command("/graph list"))
    assert "正式复习池" in inv
    assert "笔记工具可读范围(PA_NOTES_ROOTS)" in inv
    assert "[脏:env_var]" in inv
    assert "[脏:app_meta]" in inv
    assert "[脏:tool]" in inv

    # 2. /graph prune 先预览不删除，加 --apply 后一次性清除全部 5 条自动识别的脏数据
    preview = asyncio.run(gw.command("/graph prune"))
    assert "检测到可清理" in preview
    assert store.db.execute("SELECT COUNT(*) FROM concepts").fetchone()[0] == 7

    applied = asyncio.run(gw.command("/graph prune --apply"))
    assert "已清理" in applied
    remaining = {r["name"] for r in store.db.execute("SELECT name FROM concepts")}
    assert remaining == {"Requirement Breakdown", "Dual LLM"}

    # 3. /graph rm 手工踢掉 Requirement Breakdown，并加入永久忽略名单（以后不会再入库或进候选箱）
    rm_msg = asyncio.run(gw.command("/graph rm Requirement Breakdown"))
    assert "已移除「Requirement Breakdown」" in rm_msg
    remaining2 = {r["name"] for r in store.db.execute("SELECT name FROM concepts")}
    assert remaining2 == {"Dual LLM"}
    assert memory.graph.legacy._node("Requirement Breakdown") is None


def test_domain_anchor_and_candidate_inbox_in_evening_checkin(tmp_path):
    """后台抽取携带领域锚点，干净概念进入候选收件箱（Review Inbox）并在晚间打卡展示，而不是直接塞进每日复习题。"""
    captured_inputs = []

    def concept_script(messages):
        captured_inputs.append(messages[-1]["content"])
        return {
            "concepts": [
                {"name": "Prompt Injection", "signal": 0},
                {"name": "笔记工具可读范围(PA_NOTES_ROOTS)", "signal": -1},
                {"name": "cron提醒", "signal": -1},
            ],
            "relations": [],
        }

    router = Router(concept=[concept_script])
    memory, clock = make_memory(tmp_path, router)
    store = memory.store
    store.set_block("proactive_prefs", "关注主题：AI Security, Prompt Injection", actor="user")

    asyncio.run(memory.graph.ingest("用户：Prompt Injection 的防线是什么？", [1]))
    # 验证领域锚点确实传给了概念抽取器
    assert "<domain_focus>" in captured_inputs[0]
    assert "AI Security" in captured_inputs[0]

    # 干净概念进了候选收件箱，脏概念被挡掉，正式的 spots 复习池依然为空（绝不静默污染复习池）
    assert list_spot_candidates(store) == ["Prompt Injection"]
    assert store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 0

    # 早报不会拿未确认的候选概念冒充复习题
    plan = select_daily_plan(store, clock)
    assert all("Prompt Injection" not in p["title"] for p in plan)

    # 晚间打卡把它放在「可沉淀的候选概念」小节，而不是「到期复习」
    checkin = asyncio.run(compose_evening_checkin(store, FakeLLM(completions=["晚安"]), clock))
    assert "可沉淀的候选概念" in checkin["text"]
    assert "Prompt Injection" in checkin["text"]
    assert "到期复习" not in checkin["text"]


def test_shelved_questions_and_recall_filter_out_dirty_spots(tmp_path):
    """挂在历史脏 spot 下的疑问和对话召回都不会把脏条目漏出来。"""
    memory, clock = make_memory(tmp_path)
    store = memory.store
    now = clock.time()

    with store.db:
        store.db.execute(
            "INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, last_seen,"
            " lapses, importance, created_at) VALUES (?, ?, ?, 0, 1.0, NULL, ?, ?, 0, 1.0, ?)",
            ("spot-bad", "文件读取逐次审批", "Spots/bad.md", now, now, now),
        )
        store.db.execute(
            "INSERT INTO spots(id, title, path, level, half_life_days, last_review, due, last_seen,"
            " lapses, importance, created_at) VALUES (?, ?, ?, 0, 1.0, NULL, ?, ?, 0, 1.0, ?)",
            ("spot-good", "Dual LLM", "Spots/Dual LLM.md", now, now, now),
        )

    add_question(store, clock, spot_id="spot-bad", text="文件读取逐次审批怎么关？", qid="q-bad")
    add_question(store, clock, spot_id="spot-good", text="Dual LLM 如何防间接注入？", qid="q-good")
    # 时间推进 10 天，让两条疑问都进入搁置状态
    clock.advance(days=10)

    shelved = list_shelved_questions(store, clock, min_days=7.0)
    assert [q["id"] for q in shelved] == ["q-good"]

    plan = select_daily_plan(store, clock)
    joined = "\n".join(p["title"] for p in plan)
    assert "文件读取逐次审批" not in joined

    recalled = recall_spots_block(store, clock, "文件读取逐次审批 和 Dual LLM")
    assert "Dual LLM" in recalled
    assert "文件读取逐次审批" not in recalled
