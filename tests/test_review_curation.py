"""每日复习防污染专项测试：真实污染样本、领域锚定、候选收件箱、全读路径收口与 /沉淀 rm。"""
import asyncio

from myagent.llm import FakeLLM
from myagent.extensions.learning.questions import add_question, list_shelved_questions
from myagent.extensions.learning.index import scan_vault
from myagent.extensions.learning.spots import discover_candidates, list_spot_candidates, push_spot_candidates, recall_spots_block
from helpers import Router, compose_evening_checkin, make_gateway, make_memory, select_daily_plan


def test_pool_list_and_permanent_dismiss(tmp_path):
    """/沉淀 list 看复习池和候选；/沉淀 rm 移出后，夜里扫描和后台抽取都不会再把它捡回来，重新沉淀才算数。"""
    vault = tmp_path / "vault"
    (vault / "Spots").mkdir(parents=True)
    (vault / "Spots" / "Requirement Breakdown.md").write_text("# 需求拆解", encoding="utf-8")
    gw, _, memory, clock, _ = make_gateway(tmp_path, [], vault=vault)
    store = memory.store
    scan_vault(vault, store, clock)
    push_spot_candidates(store, ["Dual LLM", "cron提醒"])
    inv = asyncio.run(gw.command("/沉淀 list"))
    assert "Requirement Breakdown（level=0）" in inv and "- Dual LLM" in inv and "cron提醒" not in inv
    assert "已移除「Requirement Breakdown」" in asyncio.run(gw.command("/沉淀 rm Requirement Breakdown"))
    assert "已移除「Dual LLM」" in asyncio.run(gw.command("/沉淀 rm Dual LLM"))
    scan_vault(vault, store, clock)
    assert push_spot_candidates(store, ["Dual LLM"]) == [] and list_spot_candidates(store) == []
    assert store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 0
    assert (vault / "Spots" / "Requirement Breakdown.md").is_file()              # 用户的笔记不动


def test_domain_anchor_and_candidate_inbox_in_evening_checkin(tmp_path):
    """后台抽取携带领域锚点，干净概念进入候选收件箱（Review Inbox）并在晚间打卡展示，而不是直接塞进每日复习题。"""
    captured_inputs = []

    def concept_script(messages):
        captured_inputs.append(messages[-1]["content"])
        return {
            "concepts": [
                {"name": "Prompt Injection"},
                {"name": "笔记工具可读范围(PA_NOTES_ROOTS)"},
                {"name": "cron提醒"},
            ],
        }

    router = Router(concept=[concept_script])
    memory, clock = make_memory(tmp_path, router)
    store = memory.store
    store.set_block("proactive_prefs", "关注主题：AI Security, Prompt Injection", actor="user")

    asyncio.run(discover_candidates(memory.llm, store, "用户：Prompt Injection 的防线是什么？"))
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
