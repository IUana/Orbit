"""第二阶段 Learning（W4–W6）离线单元测试：
Vault 索引与 agent_hash 护栏、Spot 沉淀与 Mem0 去重、半衰期掌握度与严格证据边界、
疑问 7 天搁置提醒、/复盘 追问访谈与 Playbook、MOC 重建与 graph.json 无损着色、Skill 审批与白名单拦截。
全部离线，使用 FakeLLM / FakeClock / FakeChannel / 临时目录。
"""
import asyncio
import json
import logging
import math
import tempfile
from datetime import datetime
from pathlib import Path

from helpers import call, make_gateway, make_memory, say
from myagent.llm import FakeLLM
from myagent.personal.channels import Inbound
from myagent.personal.daily.checkin import compose_evening_checkin
from myagent.personal.daily.planner import select_daily_plan
from myagent.personal.skills import (
    approve_skill,
    propose_skill_from_playbook,
)
from myagent.personal.vault.graphcolor import TIER_COLORS, update_obsidian_graph_colors
from myagent.personal.vault.index import safe_write_vault_file, scan_vault
from myagent.personal.vault.mastery import (
    MIN_HALF_LIFE,
    TARGET_R,
    extract_spot_evidence_from_turns,
    record_mastery_event,
    retention,
)
from myagent.personal.vault.moc import rebuild_mocs
from myagent.personal.vault.playbooks import record_playbook_use
from myagent.personal.vault.questions import add_question, list_shelved_questions, resolve_question, snooze_question
from myagent.personal.vault.spots import commit_spot_preview, propose_spot
from myagent.tools import ToolError


def test_vault_index_agent_hash_guardrail_and_wikilinks():
    async def scenario(tmp):
        vault = Path(tmp) / "vault"
        vault.mkdir()
        memory, clock = make_memory(tmp, start=datetime(2026, 12, 15, 10, 0))
        store = memory.store

        # 1. 目录白名单护栏：禁止写允许目录之外
        try:
            safe_write_vault_file(
                vault, store, "Personal/Secret.md", "hack",
                note_id="bad-1", kind="human", title="Secret", clock=clock,
            )
            raise AssertionError("应当拒绝写入非白名单目录")
        except PermissionError:
            pass

        # 2. 写入 Spots/ 并解析 [[wikilink]]（含悬空链接）
        res1 = safe_write_vault_file(
            vault, store, "Spots/Dual LLM.md",
            "---\nid: spot-dual\ntags: [Agent Security]\n---\n\n隔离模式参考 [[CaMeL]] 与 [[Privilege Separation]]。\n",
            note_id="spot-dual", kind="spot", title="Dual LLM", clock=clock,
        )
        assert res1["written"] is True
        links = store.db.execute("SELECT dst_title, dst_id FROM links WHERE src_id = 'spot-dual'").fetchall()
        assert {(r["dst_title"], r["dst_id"]) for r in links} == {("CaMeL", None), ("Privilege Separation", None)}

        # 创建 [[CaMeL]] 后悬空链接自动闭合
        safe_write_vault_file(
            vault, store, "Spots/CaMeL.md",
            "---\nid: spot-camel\ntags: [Agent Security]\n---\n\n能力安全隔离。\n",
            note_id="spot-camel", kind="spot", title="CaMeL", clock=clock,
        )
        camel_link = store.db.execute(
            "SELECT dst_id FROM links WHERE src_id = 'spot-dual' AND dst_title = 'CaMeL'"
        ).fetchone()
        assert camel_link["dst_id"] == "spot-camel"

        # 3. agent_hash 护栏：用户在 Obsidian 手改后 owner 变为 human，禁止覆盖
        dual_path = vault / "Spots" / "Dual LLM.md"
        dual_path.write_text(dual_path.read_text(encoding="utf-8") + "\n我的 Obsidian 笔记修改\n", encoding="utf-8")
        res_block = safe_write_vault_file(
            vault, store, "Spots/Dual LLM.md", "企图覆盖",
            note_id="spot-dual", kind="spot", title="Dual LLM", clock=clock,
        )
        assert res_block["written"] is False and res_block["reason"] == "owner_human"
        assert "我的 Obsidian 笔记修改" in dual_path.read_text(encoding="utf-8")

        # 4. 手写笔记（human）中引用 Spot，只读索引并产生 kind='note' 证据（同一内容重扫不重复记录）
        human_dir = vault / "Reading"
        human_dir.mkdir()
        (human_dir / "我的安全笔记.md").write_text("我在实践 [[Dual LLM]] 来防御注入。\n", encoding="utf-8")
        stats1 = scan_vault(vault, store, clock)
        assert stats1["note_evidences"] == 1
        assert stats1["dangling_links"] == 1  # Privilege Separation 仍悬空
        sp_dual = store.db.execute("SELECT level FROM spots WHERE id = 'spot-dual'").fetchone()
        assert sp_dual["level"] == 2
        stats2 = scan_vault(vault, store, clock)
        assert stats2["note_evidences"] == 0  # 内容 hash 没变，不重复记

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_spot_dedup_preview_commit_and_recall_with_mastery():
    async def scenario(tmp):
        vault = Path(tmp) / "vault"
        vault.mkdir()
        bg = FakeLLM(completions=[
            # /沉淀 Dual LLM 的草稿生成
            {"title": "Dual LLM", "aliases": ["双模型隔离"], "tags": ["Agent Security"],
             "definition": "用无工具 LLM 隔离不可信输入。", "explanation": "消除注入工具调用面。",
             "example": "邮件分读器", "related": ["CaMeL"]},
            # 第二次沉淀同义词 “双 LLM 隔离” -> 去重判定 SAME
            {"title": "双 LLM 隔离", "aliases": [], "tags": ["Agent Security"],
             "definition": "同义概念", "explanation": "...", "example": "...", "related": []},
            {"op": "SAME", "target": 0},
        ])
        gw, main_llm, memory, clock, channels = make_gateway(
            tmp, [{"content": "Dual LLM 把工具权限拿掉。"}], vault=vault, start=datetime(2026, 12, 16, 10, 0)
        )
        memory.llm = bg

        # 1. /沉淀 只生成预览卡，未确认前不写盘
        out = await gw.command("/沉淀 Dual LLM", channel="fake")
        assert "Spot 预览（NEW" in out
        assert not (vault / "Spots").exists()
        pid = out.split("id=`")[1].split("`")[0]

        # 2. 确认写入 Spots/，新 spot h=1d 立即进入复习
        res_commit = await gw.command(f"/沉淀 confirm {pid}")
        assert "已写入 Spot" in res_commit
        assert (vault / "Spots" / "Dual LLM.md").is_file()
        sp = memory.store.db.execute("SELECT * FROM spots WHERE title = 'Dual LLM'").fetchone()
        assert sp["level"] == 0 and sp["half_life_days"] == 1.0 and sp["due"] <= clock.time()

        # 3. Mem0 式去重：alias 精确命中 & LLM SAME 判定不建重复文件
        dup = await propose_spot(bg, memory.store, clock, concept="双 LLM 隔离", vault_root=vault)
        assert dup["op"] == "SAME" and dup["spot_id"] == sp["id"]

        # 4. before_run 召回带 <recalled_spots>，/graph 切换到 Spot 视图，spot_read 仅记 exposure
        add_question(memory.store, clock, spot_id=sp["id"], text="输出侧注入怎么办？")
        bg.completions.extend([{"facts": []}, {"evidences": []}])  # extract_facts + spot_evidence
        await say(gw, "Dual LLM 怎么防注入？")
        user_msg = main_llm.seen[-1][-1]["content"]
        assert "<recalled_spots>" in user_msg and "Dual LLM" in user_msg and "输出侧注入怎么办？" in user_msg
        graph_desc = await gw.command("/graph Dual LLM")
        assert "半衰期=1.0天" in graph_desc and "输出侧注入怎么办？" in graph_desc

        tools = {t.name: t for t in memory.tools()}
        read_res = await tools["spot_read"].call(concept="Dual LLM")
        assert "隔离模式" in read_res or "用无工具 LLM 隔离不可信输入" in read_res
        sp_after = memory.store.db.execute("SELECT level, half_life_days FROM spots WHERE id = ?", (sp["id"],)).fetchone()
        assert sp_after["level"] == 0 and sp_after["half_life_days"] == 1.0  # exposure 不抬高掌握度

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_spot_write_time_validation_rejects_dirty_titles(caplog):
    """写时校验：脏标题不进 spots 图谱（也不落盘），干净条目照常写入，混合扫描不中断。"""

    async def scenario(tmp):
        vault = Path(tmp) / "vault"
        vault.mkdir()
        memory, clock = make_memory(tmp, start=datetime(2026, 12, 20, 10, 0))
        store = memory.store

        # 1. 安全写入入口：脏标题既不落盘也不进 spots 表（防止 scan_vault 之后捡回来）
        res = safe_write_vault_file(
            vault, store, "Spots/PA_HOME.md", "---\nid: spot-pa\n---\n\nx\n",
            note_id="spot-pa", kind="spot", title="PA_HOME", clock=clock,
        )
        assert res["written"] is False and res["reason"] == "not_reviewable"
        assert not (vault / "Spots" / "PA_HOME.md").exists()
        assert store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 0

        # 2. 干净条目照常写入（写时校验不误伤）
        ok = safe_write_vault_file(
            vault, store, "Spots/Dual LLM.md", "---\nid: spot-dual\n---\n\n隔离。\n",
            note_id="spot-dual", kind="spot", title="Dual LLM", clock=clock,
        )
        assert ok["written"] is True
        assert store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 1

        # 3. 旧代码留下的脏预览草稿：确认写入时拒绝并作废，不留永远写不进去的卡
        store.kv_set("vault_preview:spv-dirty", {
            "preview_id": "spv-dirty", "preview_type": "spot", "op": "NEW",
            "spot_id": "spot-dirty", "title": "conda",
            "rel_path": "Spots/conda.md", "markdown": "---\nid: spot-dirty\n---\n\nx\n",
            "status": "pending",
        })
        res_commit = commit_spot_preview(vault, store, clock, "spv-dirty")
        assert res_commit["written"] is False and res_commit["reason"] == "not_reviewable"
        assert store.kv_get("vault_preview:spv-dirty")["status"] == "discarded"
        assert not (vault / "Spots" / "conda.md").exists()
        assert store.db.execute("SELECT COUNT(*) FROM spots").fetchone()[0] == 1

        # 4. /沉淀：脏概念连预览卡都不生成
        rejected = await propose_spot(
            FakeLLM(completions=[]), store, clock,
            concept="C:\\Users\\me\\.myagent-personal\\memory.db", vault_root=vault,
        )
        assert rejected.get("rejected") is True and rejected["reason"] == "not_reviewable"
        # 概念干净、但 LLM 把标题改写成工具名：同样拒绝
        bg = FakeLLM(completions=[{"title": "conda", "aliases": [], "tags": [], "definition": "环境管理工具",
                                   "explanation": "...", "example": "...", "related": []}])
        rejected2 = await propose_spot(bg, store, clock, concept="环境管理", vault_root=vault)
        assert rejected2.get("rejected") is True and rejected2["title"] == "conda"

        # 5. 全量扫描混合场景：磁盘上的脏 spot 文件只进 notes、不进 spots；干净文件照常
        (vault / "Spots" / "PA_VAULT.md").write_text("---\nid: spot-pav\n---\n\nx\n", encoding="utf-8")
        stats = scan_vault(vault, store, clock)
        assert stats["notes"] >= 2
        titles = {r["title"] for r in store.db.execute("SELECT title FROM spots")}
        assert titles == {"Dual LLM"}
        assert store.db.execute("SELECT 1 FROM notes WHERE path = 'Spots/PA_VAULT.md'").fetchone() is not None

        # 6. 每个拒绝都有日志（名字 + 原因分类），不是静默丢弃
        text = "\n".join(r.getMessage() for r in caplog.records)
        assert "PA_HOME" in text and "reason=env_var" in text
        assert "conda" in text and "reason=tool" in text
        assert "reason=path" in text
        assert any(r.levelno == logging.INFO for r in caplog.records)

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        caplog.set_level(logging.INFO)
        asyncio.run(scenario(tmp))


def test_mastery_half_life_math_and_strict_evidence_boundary():
    async def scenario(tmp):
        vault = Path(tmp) / "vault"
        vault.mkdir()
        memory, clock = make_memory(tmp, start=datetime(2026, 12, 16, 10, 0))
        store = memory.store
        safe_write_vault_file(
            vault, store, "Spots/HLR.md", "---\nid: spot-hlr\n---\n\n半衰期回归。\n",
            note_id="spot-hlr", kind="spot", title="HLR", clock=clock,
        )

        # 1. exposure 绝不改变 level / h / last_review
        record_mastery_event(store, clock, spot_id="spot-hlr", kind="exposure", source="deep_read")
        r0 = store.db.execute("SELECT * FROM spots WHERE id = 'spot-hlr'").fetchone()
        assert r0["level"] == 0 and r0["half_life_days"] == 1.0 and r0["last_review"] is None

        # 2. good -> h*2, hard -> h*1.2, easy -> h*3, again -> h/2 (下限 1.0)
        r1 = record_mastery_event(store, clock, spot_id="spot-hlr", kind="review", grade="good", level_evidence=2, quote="答对了")
        assert r1["level"] == 2 and r1["half_life_days"] == 2.0
        expected_due = clock.time() + 2.0 * math.log2(1.0 / TARGET_R) * 86400.0
        assert abs(r1["due"] - expected_due) < 1e-3

        clock.advance(days=1)
        assert retention(2.0, r1["last_review"], clock.time()) > TARGET_R
        clock.advance(days=0.2)
        assert retention(2.0, r1["last_review"], clock.time()) < TARGET_R  # 过了 1.2 天，R < 0.7 到期

        r2 = record_mastery_event(store, clock, spot_id="spot-hlr", kind="review", grade="hard", level_evidence=1)
        assert r2["level"] == 2 and abs(r2["half_life_days"] - 2.4) < 1e-6  # level 取最高值，不倒退

        r3 = record_mastery_event(store, clock, spot_id="spot-hlr", kind="raw", grade="easy", level_evidence=3)
        assert r3["level"] == 3 and abs(r3["half_life_days"] - 7.2) < 1e-6

        r4 = record_mastery_event(store, clock, spot_id="spot-hlr", kind="review", grade="again", level_evidence=0)
        assert abs(r4["half_life_days"] - 3.6) < 1e-6 and r4["lapses"] == 1
        for _ in range(4):
            r4 = record_mastery_event(store, clock, spot_id="spot-hlr", kind="review", grade="again", level_evidence=0)
        assert r4["half_life_days"] == MIN_HALF_LIFE

        # 3. 严格原话 quote 校验：假引用必须被丢弃，真实引用才落库
        ev_llm = FakeLLM(completions=[{
            "evidences": [
                {"spot_id": "spot-hlr", "evidence_type": "applied_in_code", "quote": "这句是模型编的幻觉", "question": None},
                {"spot_id": "spot-hlr", "evidence_type": "explained_own_words", "quote": "半衰期翻倍就是每次答对乘二", "question": "怎么选初始半衰期？"},
            ]
        }])
        applied = await extract_spot_evidence_from_turns(
            ev_llm, store, clock,
            user_turns=[{"text": "我理解了，半衰期翻倍就是每次答对乘二", "ts": clock.time()}],
            source="session:test",
        )
        assert len(applied) == 1
        assert len(list_shelved_questions(store, clock, min_days=0.0)) == 1

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_questions_lifecycle_and_7day_shelved_reminder():
    async def scenario(tmp):
        vault = Path(tmp) / "vault"
        vault.mkdir()
        memory, clock = make_memory(tmp, start=datetime(2026, 12, 1, 21, 30))
        store = memory.store
        safe_write_vault_file(
            vault, store, "Spots/CaMeL.md", "---\nid: spot-camel\n---\n\n内容。\n",
            note_id="spot-camel", kind="spot", title="CaMeL", clock=clock,
        )
        qid = add_question(store, clock, spot_id="spot-camel", text="控制流和数据流怎么分开追踪？")
        assert list_shelved_questions(store, clock) == []

        # 推进 7 天：进入搁置列表、planner 候选池和晚间打卡消息
        clock.advance(days=7)
        shelved = list_shelved_questions(store, clock)
        assert len(shelved) == 1 and shelved[0]["id"] == qid
        plan = select_daily_plan(store, clock, free_info={"free_hours": 8.0, "max_block_hours": 4.0})
        assert any(p["kind"] == "shelved_question" for p in plan)
        checkin = await compose_evening_checkin(store, FakeLLM(completions=["今晚看看这个问题吗？"]), clock)
        assert "搁置超过 7 天的疑问" in checkin["text"] and "控制流和数据流怎么分开追踪？" in checkin["text"]

        # 改期 7 天后暂时静默；解决后不再出现
        snooze_question(store, clock, qid, days=7)
        assert list_shelved_questions(store, clock) == []
        clock.advance(days=7)
        assert len(list_shelved_questions(store, clock)) == 1
        resolve_question(store, clock, qid)
        assert list_shelved_questions(store, clock) == []

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_playbook_interview_uses_only_user_words_and_moc_coloring():
    async def scenario(tmp):
        vault = Path(tmp) / "vault"
        vault.mkdir()
        gw, llm, memory, clock, channels = make_gateway(tmp, [], vault=vault, start=datetime(2026, 12, 22, 20, 0))
        store = memory.store

        # 1. /复盘 由 agent 主导（D64）：网关不再截消息，“不明白”交给模型解释；正文只能是用户原话
        explain = "抱歉没说清楚：我想问的是这个问题是在什么情况下冒出来的，比如跑哪个程序时报了什么错。"
        trigger = "跑 PyTorch 容器时提示 CUDA unavailable"
        detail = ("宿主机 nvidia-smi 正常但容器里没有 /dev/nvidia0。后来安装 nvidia-container-toolkit 并重启 docker 服务，"
                  "启动加 --gpus all")
        llm.script.extend([
            "好，我们来复盘 Docker GPU 排错。这次问题是在什么场景下触发的？",
            lambda msgs: explain if msgs[-1]["content"].endswith("不明白，你问的是啥") else "（没收到用户的话）",
            "明白了。你是怎么定位到原因的？最后怎么解决的？",
            {"content": "", "tool_calls": [call("p1", "playbook_preview", title="Docker GPU 排错", trigger=[trigger],
                                                steps=["装好 toolkit 再重启 docker 就行"])]},
            {"content": "", "tool_calls": [call("p2", "playbook_preview", title="Docker GPU 排错", trigger=[trigger],
                                                criteria=["宿主机 nvidia-smi 正常但容器里没有 /dev/nvidia0"],
                                                steps=["安装 nvidia-container-toolkit 并重启 docker 服务", "启动加 --gpus all"])]},
            "预览卡已经发给你了，点「确认写入 Playbook」就会存进 Vault。",
        ])
        await say(gw, "/复盘 Docker GPU 排错")
        assert "开始 /复盘 访谈" in channels["fake"].replies[0]
        assert "这次问题是在什么场景下触发的" in channels["fake"].replies[-1]
        session = gw.main_agent().session
        kickoff = [e for e in session.events if e["type"] == "message" and e["message"]["role"] == "user"][-1]
        assert "【/复盘 访谈开始】" in kickoff["message"]["content"] and "raw" not in kickoff   # 说明进日志、不算用户原话

        await say(gw, "不明白，你问的是啥")
        assert channels["fake"].replies[-1] == explain and channels["fake"].cards == []
        await say(gw, trigger)
        await say(gw, detail)
        # 第一次把用户的话改写了：代码退回，模型看得到原因
        rejected = [m for m in llm.seen[-2] if m["role"] == "tool"][-1]["content"]
        assert "不是用户原话" in rejected and "装好 toolkit" in rejected
        assert len(channels["fake"].cards) == 1
        assert store.kv_get("active_interview") is None
        buttons = channels["fake"].cards[0]["elements"][-1]["actions"]
        res_pb = gw.on_card_action(buttons[0]["value"])
        assert res_pb["written"]
        pb_text = (vault / "Playbooks" / "Docker GPU 排错.md").read_text(encoding="utf-8")
        for quote in (trigger, "宿主机 nvidia-smi 正常但容器里没有 /dev/nvidia0", "启动加 --gpus all"):
            assert quote in pb_text
        assert "装好 toolkit" not in pb_text and "不明白" not in pb_text
        assert "（未提及）" in pb_text.split("## 踩过的坑")[1]

        # 自然语言取消：playbook_cancel；没有进行中的访谈时如实说
        llm.script.extend([
            {"content": "", "tool_calls": [call("r1", "review_start", topic="")]},
            "好的。这次想复盘哪件事？",
            {"content": "", "tool_calls": [call("c1", "playbook_cancel")]},
            "好，不复盘了。",
        ])
        await say(gw, "帮我复盘一下")
        assert store.kv_get("active_interview")["mode"] == "agent"
        assert "【/复盘 访谈开始】" in [m for m in llm.seen[-1] if m["role"] == "tool"][-1]["content"]
        await say(gw, "算了不复盘了")
        assert store.kv_get("active_interview") is None
        assert "没有进行中" in await gw.command("/复盘 cancel")

        # 2. MOC 自动重建与 owner=human 保护
        safe_write_vault_file(
            vault, store, "Spots/Prompt Injection.md",
            "---\nid: sp-pi\ntags: [Agent Security]\n---\n\n提示注入。\n",
            note_id="sp-pi", kind="spot", title="Prompt Injection", clock=clock,
        )
        safe_write_vault_file(
            vault, store, "Spots/Dual LLM.md",
            "---\nid: sp-dl\ntags: [Agent Security]\n---\n\n双模型隔离。\n",
            note_id="sp-dl", kind="spot", title="Dual LLM", clock=clock,
        )
        record_mastery_event(store, clock, spot_id="sp-pi", kind="review", grade="good", level_evidence=2)
        record_mastery_event(store, clock, spot_id="sp-dl", kind="review", grade="easy", level_evidence=3)

        mocs = rebuild_mocs(vault, store, clock)
        assert any(m["topic"] == "Agent Security" and m["written"] for m in mocs)
        moc_path = vault / "MOC" / "Agent Security.md"
        assert "[[Dual LLM]]" in moc_path.read_text(encoding="utf-8")

        # 用户手动改动 MOC 后，再次重建自动跳过
        moc_path.write_text(moc_path.read_text(encoding="utf-8") + "\n我的自定义 MOC 备注\n", encoding="utf-8")
        mocs2 = rebuild_mocs(vault, store, clock)
        sec_res = [m for m in mocs2 if m["topic"] == "Agent Security"][0]
        assert sec_res["written"] is False and sec_res["reason"] == "owner_human"
        assert "我的自定义 MOC 备注" in moc_path.read_text(encoding="utf-8")

        # 3. graph.json 无损着色（保留原有设置与自定义分组，不修改任何 md 笔记）
        obs_dir = vault / ".obsidian"
        obs_dir.mkdir(exist_ok=True)
        (obs_dir / "graph.json").write_text(json.dumps({
            "repelStrength": 12.5,
            "colorGroups": [
                {"query": "tag:#custom", "color": {"a": 1, "rgb": 255}},
                {"query": 'file:"Spots/Old.md"', "color": {"a": 1, "rgb": 111}, "myagent_mastery": "weak"},
            ],
        }), encoding="utf-8")
        before_spot_md = (vault / "Spots" / "Dual LLM.md").read_text(encoding="utf-8")
        c_res = update_obsidian_graph_colors(vault, store, clock)
        assert c_res["counts"]["learning"] == 1 and c_res["counts"]["mastered"] == 1
        graph_cfg = json.loads((obs_dir / "graph.json").read_text(encoding="utf-8"))
        assert graph_cfg["repelStrength"] == 12.5
        queries = [g["query"] for g in graph_cfg["colorGroups"]]
        assert "tag:#custom" in queries
        assert not any("Old.md" in q for q in queries)
        assert any(g["color"]["rgb"] == TIER_COLORS["mastered"] and "Dual LLM.md" in g["query"] for g in graph_cfg["colorGroups"])
        assert (vault / "Spots" / "Dual LLM.md").read_text(encoding="utf-8") == before_spot_md

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def _tc(id_, tool_name, **args):
    return {"id": id_, "type": "function", "function": {"name": tool_name, "arguments": json.dumps(args, ensure_ascii=False)}}


def test_skill_promotion_approval_progressive_disclosure_and_whitelist_guard():
    async def scenario(tmp):
        vault = Path(tmp) / "vault"
        notes = Path(tmp) / "notes"
        notes.mkdir()
        (notes / "guide.md").write_text("参考文档内容\n", encoding="utf-8")

        # 两次对话剧本：
        # 第1次：skill_load("check-notes") -> list_notes()（白名单内，允许）-> 完成
        # 第2次：skill_load("check-notes") -> cron_add(...)（白名单外，拦截并记录）-> 完成
        script = [
            {"content": None, "tool_calls": [_tc("s1", "skill_load", name="check-notes")]},
            {"content": None, "tool_calls": [call("s2", "list_notes")]},
            {"content": "已按技能列出学习目录。"},
            {"content": None, "tool_calls": [_tc("s3", "skill_load", name="check-notes")]},
            {"content": None, "tool_calls": [_tc("s4", "cron_add", name="hack", prompt="x", kind="daily", at="09:00")]},
            {"content": "调用被拦截，无法创建定时任务。"},
        ]
        gw, llm, memory, clock, channels = make_gateway(
            tmp, script, approvals=["once"], vault=vault, notes_roots=[notes], notes_write_dir=notes,
            start=datetime(2026, 12, 29, 10, 0),
        )
        store = memory.store

        # 1. Playbook 必须先复用 >= 2 次且有用，才能升级为 Skill
        with store.db:
            store.db.execute(
                "INSERT INTO playbooks(id, path, title, uses, helpful, status)"
                " VALUES ('pb-1', 'Playbooks/笔记检查.md', '笔记检查', 0, 0, 'active')"
            )
        assert record_playbook_use(store, "pb-1", helpful=True)["can_promote"] is False
        try:
            propose_skill_from_playbook(
                store, clock, gw.cfg.home, playbook_id="pb-1", name="check-notes",
                description="列出并检查学习目录笔记", tools=["list_notes", "read_note"],
                stop="完成目录检查后停止", valid_tool_names=set(gw.tools),
            )
            raise AssertionError("复用未满 2 次不应允许升级")
        except ValueError:
            pass
        assert record_playbook_use(store, "pb-1", helpful=True)["can_promote"] is True

        # 2. 提议生成 SKILL.md（初始 proposed）：未审批前不可进 system prompt，也不可 skill_load
        proposed = propose_skill_from_playbook(
            store, clock, gw.cfg.home, playbook_id="pb-1", name="check-notes",
            description="列出并检查学习目录笔记", tools=["list_notes", "read_note"],
            stop="完成目录检查后停止", valid_tool_names=set(gw.tools),
        )
        assert Path(proposed["path"]).is_file() and proposed["status"] == "proposed"
        assert "check-notes" not in gw.system_prompt()
        try:
            await gw.tools["skill_load"].call(name="check-notes")
            raise AssertionError("未审批的 skill 不得加载")
        except ToolError:
            pass

        # 3. 用户审批生效：渐进式披露（只露名字和一句话简介），执行白名单放行与记录
        await gw.command("/skill approve check-notes")
        sys_p = gw.system_prompt()
        assert "<available_skills>" in sys_p and "check-notes: 列出并检查学习目录笔记" in sys_p
        assert "完成目录检查后停止" not in sys_p  # 完整内容不进 system prompt，只按需加载

        await say(gw, "用 check-notes 检查一下笔记")
        assert "已按技能列出学习目录。" in channels["fake"].replies[-1]
        runs = store.db.execute("SELECT * FROM skill_runs ORDER BY id ASC").fetchall()
        assert len(runs) == 1 and runs[0]["ok"] == 1 and runs[0]["steps"] == 1
        # system_prompt 变化已落入会话日志（不变量 2）
        sp_events = [e for e in gw.main.session.events if e.get("type") == "system_prompt"]
        assert sp_events and "check-notes" in sp_events[-1]["text"]

        # 4. 执行期越权调用白名单外工具（cron_add）被 before_tool 拦截、补齐 tool 错误结果、不弹窗、触发修订提议
        await say(gw, "再跑一次 check-notes")
        assert channels["fake"].asked == []  # 直接被白名单拦截，不弹审批卡片
        assert "修订提议" in channels["fake"].replies[-1]
        tool_msgs = [m for m in gw.main.session.messages() if m["role"] == "tool"]
        assert any("仅允许使用白名单工具" in m["content"] and "cron_add" in m["content"] for m in tool_msgs)
        runs2 = store.db.execute("SELECT * FROM skill_runs ORDER BY id DESC").fetchall()
        assert runs2[0]["ok"] == 0 and "cron_add" in runs2[0]["error"]
        revs = store.kv_get("skill_revision_proposals", [])
        assert revs and revs[-1]["skill"] == "check-notes"

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        asyncio.run(scenario(tmp))


def test_check_verbatim_tolerates_punctuation_but_not_paraphrase(tmp_path):
    from myagent.personal.vault.playbooks import begin_review_interview, check_verbatim, has_active_interview

    said = ["宿主机 nvidia-smi 正常，但容器里没有 /dev/nvidia0。", "后来重装了 toolkit"]
    ok = {"criteria": ["宿主机nvidia-smi正常 但容器里没有/dev/nvidia0"], "steps": ["重装了 Toolkit！"]}
    assert check_verbatim(ok, said) == []
    bad = {"steps": ["重新安装 toolkit", "。", "正常后来重装了"]}      # 改写 / 太短 / 跨两条消息拼接
    assert check_verbatim(bad, said) == ["重新安装 toolkit", "。", "正常后来重装了"]

    memory, clock = make_memory(tmp_path)
    memory.store.kv_set("active_interview", {"topic": "旧版", "step": 2, "answers": {}})   # D64 之前的状态
    assert not has_active_interview(memory.store)
    res = begin_review_interview(memory.store, clock, "  Docker:GPU  ")
    assert res["topic"] == "Docker_GPU" and has_active_interview(memory.store) and "主题：Docker_GPU" in res["guide"]
