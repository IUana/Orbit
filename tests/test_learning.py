"""学习助理（D66 先修边与学习路径 · D67 测验与证据分级 · D68 误解）。全部离线：FakeLLM、FakeClock、临时 Vault。"""
import asyncio
import json
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from helpers import Router, call, compose_evening_checkin, make_gateway, make_memory, say, select_daily_plan
from myagent.llm import FakeLLM
from myagent.personal.memory.store import MemoryStore
from myagent.personal.tasks import create_task
from myagent.extensions.learning import misconceptions as mc
from myagent.extensions.learning import paths as paths_mod
from myagent.extensions.learning import quiz as quiz_mod
from helpers import safe_write_vault_file
from myagent.extensions.learning.index import scan_vault
from myagent.personal.vault import parse_frontmatter
from myagent.extensions.learning.mastery import (compute_spot_importances, extract_spot_evidence_from_turns, grade_answer,
                                            record_mastery_event)
from myagent.extensions.learning.questions import add_question
from myagent.extensions.learning.prereqs import cycle_edges, order_steps, parse_requires, unmet_prereqs
from myagent.extensions.learning.spots import commit_spot_preview, propose_spot, recall_spots_block

START = datetime(2026, 12, 12, 20, 0)


def _spot(vault, store, clock, sid, title, requires=(), body="定义略。"):
    meta = f"---\nid: {sid}\n" + (f"requires: [{', '.join(chr(34) + '[[' + r + ']]' + chr(34) for r in requires)}]\n"
                                  if requires else "") + "---\n\n"
    return safe_write_vault_file(vault, store, f"Spots/{title}.md", meta + f"# {title}\n\n## 定义\n{body}\n",
                                 note_id=sid, kind="spot", title=title, clock=clock)


def _recording(*replies):
    """complete() 不记 seen：用 callable 顺带记下每次收到的 messages。"""
    queue, seen = list(replies), []

    def comp(messages):
        seen.append(messages)
        return queue.pop(0)
    return FakeLLM(completions=comp), seen


def _master(store, clock, sid, level=2):
    record_mastery_event(store, clock, spot_id=sid, kind="review", grade="easy", level_evidence=level)


# ---------------- D67 换算表与 level 规则 ----------------

def test_grade_answer_discrete_table():
    assert grade_answer("correct", 0, "explain") == ("good", 2, None)
    assert grade_answer("correct", 1, "explain") == ("hard", 2, None)
    assert grade_answer("correct", 2, "explain") == ("hard", 1, None)
    assert grade_answer("partial", 0, "apply") == ("hard", 2, None)
    assert grade_answer("correct", 3, "apply") == ("again", 0, 2)      # 看过答案 = 没答出来
    assert grade_answer("incorrect", 0, "recall") == ("again", 0, 0)
    assert grade_answer("correct", 0, "transfer") == ("good", 3, None)
    assert grade_answer("skipped", 0, "explain") is None


def test_only_quiz_failure_lowers_level(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    _spot(vault, store, clock, "sp-a", "Dual LLM")
    _master(store, clock, "sp-a", 3)
    # 对话里说“忘了”：只缩半衰期，不降 level
    res = record_mastery_event(store, clock, spot_id="sp-a", kind="raw", grade="again", level_evidence=0)
    assert res["level"] == 3 and res["lapses"] == 1
    # 测验在“解释”题上答错：降到 1
    g, lvl, drop = grade_answer("incorrect", 0, "explain")
    res = record_mastery_event(store, clock, spot_id="sp-a", kind="review", grade=g, level_evidence=lvl,
                               qtype="explain", hint_level=0, result="incorrect", drop_to=drop)
    assert res["level"] == 1
    row = store.db.execute("SELECT qtype, hint_level, result FROM mastery_events WHERE kind = 'review'"
                           " ORDER BY id DESC LIMIT 1").fetchone()
    assert tuple(row) == ("explain", 0, "incorrect")


# ---------------- D68 误解生命周期 ----------------

def test_misconception_lifecycle(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    _spot(tmp_path / "vault", store, clock, "sp-r", "RLHF")
    # 对话来的先 suspected；针对题答对 → 排除
    s = mc.add_misconception(store, clock, spot_id="sp-r", text="以为奖励模型推理时也要跑", quote="奖励模型推理时也在跑吧",
                             source="chat")
    assert s["status"] == "suspected"
    assert mc.after_answer(store, clock, s["id"], result="correct", hint_level=0, qtype="explain")["status"] == "dismissed"
    # 测验来的直接 active；讲解后（下一次 quiz_next）→ repairing
    m = mc.add_misconception(store, clock, spot_id="sp-r", text="以为 PPO 不需要参考模型", quote="PPO 不用参考模型",
                             source="quiz")
    assert m["status"] == "active"
    assert mc.list_for_spot(store, "sp-r") == [m]
    mc.mark_explained(store, clock, [m["id"]])
    assert mc.get(store, m["id"])["status"] == "repairing"
    # 不满 24 小时：迁移题无提示答对也不算解决，测验也不出验证题
    clock.advance(hours=2)
    assert mc.target_for_quiz(store, "sp-r", clock.time()) is None
    assert mc.after_answer(store, clock, m["id"], result="correct", hint_level=0, qtype="transfer")["status"] == "repairing"
    clock.advance(hours=23)
    assert mc.target_for_quiz(store, "sp-r", clock.time())["id"] == m["id"]
    # 有提示答对保持 repairing；不是迁移题也不算
    assert mc.after_answer(store, clock, m["id"], result="correct", hint_level=1, qtype="transfer")["status"] == "repairing"
    assert mc.after_answer(store, clock, m["id"], result="correct", hint_level=0, qtype="explain")["status"] == "repairing"
    # 答错 → 回到 active
    assert mc.after_answer(store, clock, m["id"], result="incorrect", hint_level=0, qtype="transfer")["status"] == "active"
    mc.mark_explained(store, clock, [m["id"]])
    clock.advance(hours=25)
    assert mc.after_answer(store, clock, m["id"], result="correct", hint_level=0, qtype="transfer")["status"] == "resolved"
    # 写入黑名单照样生效（不变量 10）
    assert mc.add_misconception(store, clock, spot_id="sp-r", text="密钥是 sk-abcdefghijklmnopqrstuvwx1234",
                                quote="x", source="quiz") is None


def test_chat_evidence_records_suspected_misconception_without_touching_mastery(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store = memory.store
    _spot(tmp_path / "vault", store, clock, "sp-r", "RLHF")
    said = "我记得 RLHF 的奖励模型在推理时也要一直跑"
    llm = FakeLLM(completions=[{"evidences": [
        {"spot_id": "sp-r", "evidence_type": "stated_misconception", "quote": said,
         "misconception": "以为奖励模型在推理时也要运行"},
        {"spot_id": "sp-r", "evidence_type": "stated_misconception", "quote": "编造的话", "misconception": "x"},
    ]}])
    asyncio.run(extract_spot_evidence_from_turns(llm, store, clock, user_turns=[{"text": said}]))
    rows = mc.list_for_spot(store, "sp-r")
    assert [(r["status"], r["source"], r["quote"]) for r in rows] == [("suspected", "chat", said)]
    assert store.db.execute("SELECT COUNT(*) FROM mastery_events WHERE spot_id = 'sp-r' AND kind = 'raw'").fetchone()[0] == 0


# ---------------- D66 先修边 ----------------

def test_parse_requires_formats():
    assert parse_requires({"requires": ["[[A]]", "B", "[[C|别名]]", "A"]}) == ["A", "B", "C"]
    assert parse_requires({"requires": "[[A]]"}) == ["A"]
    assert parse_requires({}) == []
    meta, _ = parse_frontmatter('---\nrequires: ["[[Policy Gradient]]", "[[KL 散度]]"]\n---\nx')
    assert parse_requires(meta) == ["Policy Gradient", "KL 散度"]


def test_frontmatter_requires_indexed_cycle_ignored_and_topological_order(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    _spot(vault, store, clock, "sp-rlhf", "RLHF", requires=["PPO", "Reward Model"])
    _spot(vault, store, clock, "sp-ppo", "PPO", requires=["Policy Gradient"])
    _spot(vault, store, clock, "sp-rm", "Reward Model")
    _spot(vault, store, clock, "sp-pg", "Policy Gradient")
    _spot(vault, store, clock, "sp-x", "X 概念", requires=["Y 概念"])
    _spot(vault, store, clock, "sp-y", "Y 概念", requires=["X 概念"])
    scan_vault(vault, store, clock)
    edges = {(r[0], r[1]) for r in store.db.execute("SELECT src_id, dst_id FROM prereqs WHERE source = 'curated'")}
    assert {("sp-rlhf", "sp-ppo"), ("sp-rlhf", "sp-rm"), ("sp-ppo", "sp-pg"), ("sp-x", "sp-y")} <= edges
    assert cycle_edges(store) == {("sp-x", "sp-y"), ("sp-y", "sp-x")}
    # wikilink 表不受影响：requires 不是“相关”
    assert store.db.execute("SELECT COUNT(*) FROM links WHERE src_id = 'sp-rlhf'").fetchone()[0] == 0

    _master(store, clock, "sp-rm")
    steps = order_steps(store, clock, ["sp-rlhf", "sp-ppo", "sp-rm", "sp-pg", "sp-x", "sp-y"],
                        list(edges))
    order = [s["id"] for s in steps]
    assert order.index("sp-pg") < order.index("sp-ppo") < order.index("sp-rlhf")
    assert order.index("sp-rm") < order.index("sp-rlhf")
    assert {"sp-x", "sp-y"} <= set(order)                       # 环上的节点照样排进来
    assert [s["id"] for s in steps if s["ok"]] == ["sp-rm"]
    # 召回块用：未达标的 curated 先修，掌握度低的在前
    assert [s["id"] for s in unmet_prereqs(store, clock, "sp-rlhf")] == ["sp-ppo"]


def test_recall_block_shows_misconception_and_prereq_hint_once(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    _spot(vault, store, clock, "sp-ppo", "PPO", requires=["Policy Gradient"])
    _spot(vault, store, clock, "sp-pg", "Policy Gradient")
    scan_vault(vault, store, clock)
    mc.add_misconception(store, clock, spot_id="sp-ppo", text="以为 PPO 不需要参考模型", quote="q", source="quiz")
    mc.add_misconception(store, clock, spot_id="sp-ppo", text="怀疑的那条", quote="q", source="chat")
    hinted: set = set()
    block = recall_spots_block(store, clock, "PPO 的 clip 是干嘛的", hinted=hinted)
    assert "用户曾认为“以为 PPO 不需要参考模型”" in block and "怀疑的那条" not in block   # suspected 不进召回块
    assert "先修未达标：[[Policy Gradient]]" in block and "不要反问或拦着" in block
    again = recall_spots_block(store, clock, "PPO 还有什么要注意的", hinted=hinted)
    assert "先修未达标" not in again                                                    # 同一会话只提一次
    assert "先修未达标" not in recall_spots_block(store, clock, "PPO")                   # 没给 hinted 就不提示


def test_spot_draft_picks_requires_from_existing_and_commit_indexes_them(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    _spot(vault, store, clock, "sp-pg", "Policy Gradient")
    llm, seen = _recording(
        {"title": "PPO", "definition": "一种策略梯度算法。", "requires": ["policy gradient", "不存在的概念", "PPO"]},
        {"op": "NEW"},
    )
    preview = asyncio.run(propose_spot(llm, store, clock, concept="PPO", vault_root=vault))
    assert preview["requires"] == ["Policy Gradient"]                 # 只认已有 spot，用库里的原名，不能依赖自己
    assert "<existing>" in seen[0][-1]["content"] and "Policy Gradient" in seen[0][-1]["content"]
    assert "**先修**：[[Policy Gradient]]" in json.dumps(preview["card"], ensure_ascii=False)
    res = commit_spot_preview(vault, store, clock, preview["preview_id"])
    assert res["written"]
    meta, _ = parse_frontmatter((vault / "Spots" / "PPO.md").read_text(encoding="utf-8"))
    assert parse_requires(meta) == ["Policy Gradient"]
    assert store.db.execute("SELECT dst_id FROM prereqs WHERE src_id = ? AND source = 'curated'",
                            (preview["spot_id"],)).fetchone()[0] == "sp-pg"


# ---------------- D66 学习路径 ----------------

def test_plan_path_infers_once_commit_writes_agent_spots_only_and_feeds_daily_plan(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    _spot(vault, store, clock, "sp-rlhf", "RLHF")
    _spot(vault, store, clock, "sp-ppo", "PPO")
    _spot(vault, store, clock, "sp-pg", "Policy Gradient")
    _spot(vault, store, clock, "sp-rm", "Reward Model")
    # 用户改过 PPO：agent 之后只能提议（不变量 8）
    ppo = vault / "Spots" / "PPO.md"
    ppo.write_text(ppo.read_text(encoding="utf-8") + "\n我自己补的一句。\n", encoding="utf-8")
    scan_vault(vault, store, clock)
    _master(store, clock, "sp-pg")
    llm, seen = _recording({"topic": "RLHF", "steps": [
        {"name": "优势函数"}, {"name": "ppo", "requires": ["Policy Gradient", "优势函数"]},
        {"name": "policy gradient"}, {"name": "Bradley-Terry 模型"},
        {"name": "Reward Model", "requires": ["Bradley-Terry 模型"]},
        {"name": "RLHF", "requires": ["PPO", "Reward Model"]},
    ]})
    p = asyncio.run(paths_mod.plan_path(llm, store, clock, "RLHF", vault_root=vault))
    assert "学习路径规划助手" in seen[0][0]["content"]
    # 保持模型给的学习顺序，只把先修（Policy Gradient）提到前面；同名的认回库里的原名
    assert [s["title"] for s in p["steps"]] == ["优势函数", "Policy Gradient", "PPO", "Bradley-Terry 模型", "Reward Model", "RLHF"]
    assert [s["title"] for s in p["steps"] if s["id"] is None] == ["优势函数", "Bradley-Terry 模型"]
    assert "✓ [[Policy Gradient]]" in p["markdown"] and "推断为「RLHF」的先修" in p["markdown"]
    assert "「PPO」是你改过的笔记" in p["markdown"]
    assert store.db.execute("SELECT COUNT(*) FROM prereqs WHERE source = 'model_inferred' AND status = 'proposed'"
                            ).fetchone()[0] == 3
    assert store.db.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 0      # 预览不落任务、不建占位
    assert store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 4

    res = paths_mod.commit_path(vault, store, clock, p["preview_id"])
    assert res["steps"] == 6 and res["new"] == 2 and res["written_edges"] == 2 and res["proposed_edges"] == 1
    meta, _ = parse_frontmatter((vault / "Spots" / "RLHF.md").read_text(encoding="utf-8"))
    assert parse_requires(meta) == ["PPO", "Reward Model"]
    assert "requires" not in parse_frontmatter(ppo.read_text(encoding="utf-8"))[0]
    assert store.db.execute("SELECT status FROM prereqs WHERE src_id = 'sp-ppo'").fetchone()[0] == "proposed"
    assert paths_mod.commit_path(vault, store, clock, p["preview_id"])["written"] is False   # 只能确认一次
    # 再规划同一个目标：已有 curated 先修，不再调模型
    p2 = asyncio.run(paths_mod.plan_path(FakeLLM(completions=[]), store, clock, "rlhf", vault_root=vault))
    assert p2["used_model"] is False and p2["goal"] == "RLHF" and {s["id"] for s in p2["steps"]} == {"sp-rlhf", "sp-ppo", "sp-rm"}   # PPO→PG 还只是提议

    task = paths_mod.find_path(store, "RLHF")
    assert task["kind"] == "path" and task["status"] == "active"
    for title in ("优势函数", "Bradley-Terry 模型"):
        assert paths_mod.next_steps(store, clock)[0][1]["title"] != "Policy Gradient"      # 已达标的跳过
        _master(store, clock, store.db.execute("SELECT id FROM spots WHERE title = ?", (title,)).fetchone()[0])
    assert paths_mod.next_steps(store, clock)[0][1]["id"] == "sp-ppo"         # 进度按当前掌握度现算
    # PPO 刚复习过（不到期、level 1 未达标）：今日计划里以“路径下一步”出现，而不是到期复习
    record_mastery_event(store, clock, spot_id="sp-ppo", kind="review", grade="good", level_evidence=1)
    plan = select_daily_plan(store, clock)
    assert ("path_step", "sp-ppo") in [(c["kind"], c["ref_id"]) for c in plan]
    assert "3/6 步达标" in paths_mod.format_paths(store, clock)


def test_tasks_kind_migration_keeps_rows_and_backs_up(tmp_path):
    db = tmp_path / "memory.db"
    con = sqlite3.connect(db)
    con.execute("""CREATE TABLE tasks(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL CHECK(kind IN ('trip')),
  space TEXT NOT NULL DEFAULT 'study', goal TEXT NOT NULL, deadline REAL,
  constraints_json TEXT NOT NULL DEFAULT '{}', steps_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL CHECK(status IN ('draft','active','done','closed')),
  artifacts_json TEXT NOT NULL DEFAULT '[]', created_at REAL NOT NULL, updated_at REAL NOT NULL, expires_at REAL)""")
    con.execute("INSERT INTO tasks(id, kind, goal, status, created_at, updated_at) VALUES ('t1', 'trip', '去上海', 'active', 1, 1)")
    con.commit()
    con.close()
    memory, clock = make_memory(tmp_path, start=START)        # 同一个 memory.db
    store = memory.store
    assert (tmp_path / "memory.db.bak-before-d73").is_file()     # D73 起一次迁移同时加 path / goal / paused
    assert store.db.execute("SELECT goal FROM tasks WHERE id = 't1'").fetchone()[0] == "去上海"
    t = create_task(store, clock, kind="path", goal="学会 RLHF", space="study", status="active")
    g = create_task(store, clock, kind="goal", goal="持续关注 LLM 隐私泄露", space="study", status="paused")
    assert g["status"] == "paused"
    assert store.db.execute("SELECT source FROM task_view WHERE id = ?", (t["id"],)).fetchone()[0] == "task"
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(mastery_events)")}
    assert {"qtype", "hint_level", "result"} <= cols


# ---------------- D67 测验（经网关、主 agent 主导） ----------------

def test_quiz_through_gateway_locks_qtype_counts_hints_verifies_quotes(tmp_path):
    async def scenario():
        vault = tmp_path / "vault"
        vault.mkdir()
        gw, llm, memory, clock, channels = make_gateway(tmp_path, [], vault=vault, start=START)
        store = memory.store
        _spot(vault, store, clock, "sp-ppo", "PPO", body="PPO 用 clip 限制策略更新幅度。")
        _spot(vault, store, clock, "sp-kl", "KL 散度", body="衡量两个分布的差异。")
        add_question(store, clock, spot_id="sp-ppo", text="clip 的范围怎么选？")   # 抬高 PPO 的复习优先级，固定出题顺序
        compute_spot_importances(store)
        answer1 = "PPO 不需要参考模型，直接用奖励更新就行"
        answer2 = "KL 散度衡量两个分布有多不一样，不对称"
        llm.script.extend([
            {"content": "", "tool_calls": [call("n1", "quiz_next")]},
            "第一题：……请作答。",
            # 用户作答后：先改写了用户的话 → 被退回；再原样摘抄并记下误解
            {"content": "", "tool_calls": [call("g1", "quiz_grade", result="incorrect", quote="PPO 不需要参考策略")]},
            {"content": "", "tool_calls": [call("g2", "quiz_grade", result="incorrect", quote="PPO 不需要参考模型",
                                                misconception="以为 PPO 不需要参考模型")]},
            {"content": "", "tool_calls": [call("n2", "quiz_next")]},
            "其实 PPO 需要旧策略作为参照……第二题：……",
            # 用户要提示：先 quiz_hint，再给提示
            {"content": "", "tool_calls": [call("h1", "quiz_hint")]},
            "提示：想想它的对称性。",
            {"content": "", "tool_calls": [call("g3", "quiz_grade", result="correct", quote="衡量两个分布有多不一样")]},
            {"content": "", "tool_calls": [call("n3", "quiz_next")]},
            "考完了，小结……",
        ])
        await say(gw, "/测验")
        assert "开始测验：到期复习，共 2 题" in channels["fake"].replies[0]
        kickoff = [e for e in gw.main_agent().session.events
                   if e["type"] == "message" and e["message"]["role"] == "user"][-1]
        assert "【/测验 开始】" in kickoff["message"]["content"] and "raw" not in kickoff    # 说明不算用户原话
        st = store.kv_get("active_quiz")
        first = st["items"][st["current"]]
        tool_out = [m for m in llm.seen[-1] if m["role"] == "tool"][-1]["content"]
        assert f"概念「{first['title']}」" in tool_out and "题型：复述" in tool_out          # 新 spot level 0 → 复述
        assert "Spot 笔记摘要" in tool_out
        # /复盘 和测验互斥
        assert "当前正在测验" in await gw.command("/复盘 PPO")

        assert first["spot_id"] == "sp-ppo"
        await say(gw, answer1)
        tools = [m for m in llm.seen[-3] if m["role"] == "tool"]
        assert "不是用户在这道题出题之后说的原话" in tools[-1]["content"]
        graded = [m for m in llm.seen[-2] if m["role"] == "tool"][-1]["content"]
        assert "level 0" in graded and "请现在正面纠正这个误解" in graded
        # 记下时是 active；同一轮里 agent 讲解后调了 quiz_next → repairing（讲解过、待隔天验证）
        m = mc.list_for_spot(store, "sp-ppo")
        assert [(x["status"], x["source"], x["text"]) for x in m] == [("repairing", "quiz", "以为 PPO 不需要参考模型")]

        await say(gw, "给点提示吧")
        assert "第 1 级提示" in [m for m in llm.seen[-1] if m["role"] == "tool"][-1]["content"]
        await say(gw, answer2)
        ev = store.db.execute("SELECT kind, qtype, hint_level, result, grade, level_evidence FROM mastery_events"
                              " WHERE spot_id = 'sp-kl' AND kind = 'review'").fetchone()
        assert tuple(ev) == ("review", "recall", 1, "correct", "hard", 1)
        assert store.kv_get("active_quiz") is None                                          # 考完自动结束
        done = [m for m in llm.seen[-1] if m["role"] == "tool"][-1]["content"]
        assert "测验结束" in done and "「KL 散度」答对（提示 1 次）" in done
        assert "当前没有进行中的测验" in await gw.command("/测验 cancel")

    asyncio.run(scenario())


def test_quiz_topic_scope_and_no_due_message(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    _spot(vault, store, clock, "sp-rlhf", "RLHF", requires=["PPO"])
    _spot(vault, store, clock, "sp-ppo", "PPO")
    _spot(vault, store, clock, "sp-other", "Other Thing")
    scan_vault(vault, store, clock)
    for sid in ("sp-rlhf", "sp-ppo", "sp-other"):
        _master(store, clock, sid, 2)
    scope, items = quiz_mod.select_items(store, clock, "RLHF")
    assert scope == "「RLHF」及其先修" and {i["spot_id"] for i in items} == {"sp-rlhf", "sp-ppo"}
    assert all(i["qtype"] == "apply" for i in items)          # 没到期：往上探一级（level 2 → 应用）
    with pytest.raises(ValueError, match="没有到期"):
        quiz_mod.begin(store, clock, "")
    with pytest.raises(ValueError, match="没找到"):
        quiz_mod.select_items(store, clock, "完全不相关的东西")


def test_evening_checkin_is_quiz_entry_not_template_questions(tmp_path):
    memory, clock = make_memory(tmp_path, start=START)
    store, vault = memory.store, tmp_path / "vault"
    _spot(vault, store, clock, "sp-ppo", "PPO")
    mc.add_misconception(store, clock, spot_id="sp-ppo", text="怀疑的误解", quote="q", source="chat")
    out = asyncio.run(compose_evening_checkin(store, None, clock))
    assert "**🧠 今日复习**" in out["text"] and "「PPO」" in out["text"]
    assert "1 条误解待确认" in out["text"] and "/测验" in out["text"]
    assert "请回忆" not in out["text"]


def test_quiz_grading_eval_runs_offline_and_scores_leniency(tmp_path):
    """判分校准评测本身的回归（D67 ⑧）：FakeLLM 按标注作答应全对；放宽 / 原话不对能被打出来。"""
    from eval.quiz_grading import build_messages, load_cases, run, score, summarize
    cases = load_cases()
    assert len(cases) >= 30 and len({c["id"] for c in cases}) == len(cases)
    assert {c["gold_result"] for c in cases} == {"correct", "partial", "incorrect", "skipped", "none"}
    by_answer = {c["answer"]: c for c in cases}

    def answer(messages):
        c = by_answer[messages[-1]["content"]]
        if c["gold_result"] == "none":
            return "我换个说法……"
        args = {"result": c["gold_result"], "quote": c["answer"][:12]}
        if c["gold_misconception"]:
            args["misconception"] = "一句话的错误认识"
        return {"content": None, "tool_calls": [call("g", "quiz_grade", **args)]}
    s = summarize(asyncio.run(run(FakeLLM(script=[answer] * len(cases)), cases, tmp_path / "eval")))
    assert s["agree"] == s["graded"] and s["lenient"] == 0 and s["quote_ok"] == s["quoted"]
    assert s["mis_tp"] == s["mis_gold"] == s["mis_pred"] and s["nonanswer_ok"] == s["nonanswer"]
    # 提示过程会拼进对话：quiz_hint 的工具结果用线上同一套文字
    hinted = next(c for c in cases if c.get("hints"))
    assert any("第 1 级提示" in str(m.get("content")) for m in build_messages(hinted))
    wrong = next(c for c in cases if c["gold_result"] == "incorrect")
    r = score(wrong, {"name": "quiz_grade", "args": {"result": "correct", "quote": "编出来的话"}})
    assert r["lenient"] and r["quote_ok"] is False
