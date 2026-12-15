"""四层记忆的测试：存储、检索打分、Mem0 两种模式、core memory、episodes、reflection、概念图谱。"""
import asyncio
import logging
import tempfile

from helpers import Router, make_memory
from myagent.llm import FakeLLM
from myagent.personal.memory.graph import ConceptGraph
from myagent.personal.memory.text import fts_query, tokens


def test_chinese_tokens_and_keyword_search():
    assert "上下" in tokens("上下文压缩") or "上下文" in tokens("上下文压缩")
    assert fts_query("的了") == ""   # 停用词不进查询
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp)
        store = memory.store
        a = store.add("fact", "用户在学习上下文压缩的切点选择")
        store.add("fact", "用户喜欢喝美式咖啡")
        assert list(store.keyword("切点怎么选"))[0] == a


def test_retrieval_prefers_relevant_then_important():
    async def scenario(memory):
        vec = memory.embedder.embed
        store = memory.store
        texts = ["用户用 conda 管理 Python 环境", "用户喜欢喝美式咖啡", "用户的论文截止日期是 11 月 30 日"]
        vs = await vec(texts)
        ids = [store.add("fact", t, importance=imp, vec=v) for t, imp, v in zip(texts, [5, 2, 9], vs)]
        hits = await memory.retriever.search("python 环境用什么管理", k=3)
        assert hits[0].id == ids[0]
        assert set(hits[0].parts) == {"recency", "relevance", "keyword", "importance"}
        assert store.recalls(1)[0]["results"][0]["id"] == ids[0]   # 召回被记下来，/inspect 能看到打分
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp)
        asyncio.run(scenario(memory))


def test_mem0_update_supersedes_and_keeps_history():
    router = Router(
        extract=[{"facts": [{"text": "用户用 venv 管理环境", "importance": 5}]},
                 {"facts": [{"text": "用户把环境管理从 venv 换成了 conda", "importance": 6}]}],
        update=[{"ops": [{"fact": 0, "op": "UPDATE", "target": 0, "text": "用户用 conda 管理环境（之前用 venv）"}]}],
    )

    async def scenario(memory):
        src = {"origin": "owner"}
        kw = dict(context=[], source=src)
        from myagent.personal.memory.facts import extract_facts
        args = (memory.llm, memory.store, memory.retriever, memory.embedder, memory.clock)
        s1 = await extract_facts(*args, user_turns=[{"text": "我一直用 venv", "ts": memory.clock.time()}], **kw)
        assert s1["ADD"] == 1 and router.calls["update"] == []   # 库里没有相关记忆：直接 ADD，不调第二阶段
        s2 = await extract_facts(*args, user_turns=[{"text": "我现在换 conda 了", "ts": memory.clock.time()}], **kw)
        assert s2["UPDATE"] == 1
        current = memory.store.select(("fact",))
        assert [m["text"] for m in current] == ["用户用 conda 管理环境（之前用 venv）"]
        everything = memory.store.select(("fact",), include_expired=True)
        old = [m for m in everything if m["valid_to"]][0]
        assert old["text"] == "用户用 venv 管理环境" and old["superseded_by"] == current[0]["id"]
        assert [e["op"] for e in memory.store.events()][:2] == ["UPDATE", "ADD"]
        hits = await memory.retriever.search("环境管理", include_expired=True)
        assert len(hits) == 2   # “以前用什么”这类问题还能查到旧版本
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp, router)
        asyncio.run(scenario(memory))


def test_mem0_invalid_target_is_downgraded():
    """模型编了一个不存在的编号：UPDATE 降级成 ADD，DELETE 降级成 NOOP，不会误删。"""
    router = Router(extract=[{"facts": [{"text": "用户喜欢 A"}, {"text": "用户不喜欢 B"}]}],
                    update=[{"ops": [{"fact": 0, "op": "UPDATE", "target": 99, "text": "x"},
                                     {"fact": 1, "op": "DELETE", "target": "7"}]}])

    async def scenario(memory):
        memory.store.add("fact", "用户喜欢 C", vec=(await memory.embedder.embed(["用户喜欢 C"]))[0])
        from myagent.personal.memory.facts import extract_facts
        stats = await extract_facts(memory.llm, memory.store, memory.retriever, memory.embedder, memory.clock,
                                    user_turns=[{"text": "...", "ts": memory.clock.time()}], context=[], source={})
        assert stats["ADD"] == 1 and stats["NOOP"] == 1 and stats["DELETE"] == 0
        assert len(memory.store.select(("fact",))) == 2
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp, router)
        asyncio.run(scenario(memory))


def test_add_only_mode_dedups_by_hash():
    router = Router(extract=[{"facts": [{"text": "用户住在上海"}]}, {"facts": [{"text": "用户住在上海"}]}])

    async def scenario(memory):
        from myagent.personal.memory.facts import extract_facts
        for _ in range(2):
            await extract_facts(memory.llm, memory.store, memory.retriever, memory.embedder, memory.clock,
                                user_turns=[{"text": "我在上海", "ts": memory.clock.time()}], context=[], source={}, mode="add_only")
        assert len(memory.store.select(("fact",))) == 1 and router.calls["update"] == []
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp, router)
        asyncio.run(scenario(memory))


def test_soft_delete_vs_forget():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp)
        store = memory.store
        a = store.add("fact", "用户的密码提示是猫的名字")
        store.expire(a, reason="用户说不用了")
        assert store.select(("fact",)) == [] and store.get(a)["text"] == "用户的密码提示是猫的名字"
        store.forget(a)
        assert store.get(a)["text"] == "[已遗忘]"
        assert all("猫" not in (e["old_text"] or "") + (e["new_text"] or "") for e in store.events())
        assert store.keyword("猫的名字") == {}


def test_core_memory_tools():
    async def scenario(memory):
        tools = {t.name: t for t in memory.tools()}
        await tools["core_memory_append"].call(label="user_profile", text="偏好：解释用中文，术语保留英文（2026-10-25）")
        assert "偏好：解释用中文" in memory.core_prompt()
        await tools["core_memory_replace"].call(label="user_profile", old_text="用中文", new_text="用中文并给例子")
        assert "用中文并给例子" in memory.store.block("user_profile")["value"]
        try:
            await tools["core_memory_append"].call(label="current_focus", text="x" * 2000)
            raise AssertionError("应该超出上限")
        except Exception as e:
            assert "超出上限" in str(e)
        assert any(e["op"] == "CORE_REPLACE" for e in memory.store.events())
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp)
        asyncio.run(scenario(memory))


def test_reflection_cites_evidence_and_rejects_bad_ids():
    router = Router(questions=[{"questions": ["用户在学习上反复卡在哪里？"]}],
                    insights=[{"insights": [{"text": "用户在上下文管理的边界条件上反复出错", "evidence": [0, 1], "importance": 8},
                                            {"text": "这条没有有效证据", "evidence": [42]}]}])

    async def scenario(memory):
        texts = [f"用户第{i}次在压缩切点上出错" for i in range(6)]
        for t, v in zip(texts, await memory.embedder.embed(texts)):
            memory.store.add("fact", t, vec=v)
        ids = await memory.reflect()
        assert len(ids) == 1
        r = memory.store.get(ids[0])
        assert r["kind"] == "reflection" and len(r["evidence"]) == 2
        assert all(memory.store.get(i)["kind"] == "fact" for i in r["evidence"])
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp, router)
        asyncio.run(scenario(memory))


def test_importance_threshold_triggers_reflection():
    router = Router(questions=[{"questions": ["q"]}])

    async def scenario(memory):
        for i in range(6):
            memory.store.add("fact", f"事实{i}")
        memory.bump_importance(100)
        await memory.drain()
        assert router.calls["questions"] == []
        memory.bump_importance(60)            # 累计 160 ≥ 150
        await memory.drain()
        assert len(router.calls["questions"]) == 1
        assert memory.store.kv_get("importance_since_reflect") == 0.0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp, router)
        asyncio.run(scenario(memory))


def test_archive_builds_episodes_skips_tainted_and_updates_graph():
    router = Router(episode=[{"episodes": [{"text": "2026-10-25 用户问了切点怎么选，助手建议只切在 user 消息上", "importance": 6}]}],
                    concept=[{"concepts": [{"name": "切点", "signal": -1}, {"name": "compaction", "signal": 0}],
                              "relations": [{"src": "切点", "rel": "part_of", "dst": "compaction"}]}])

    async def scenario(memory, tmp):
        from pathlib import Path
        from myagent.session import Session
        s = Session(Path(tmp) / "s.jsonl", clock=memory.clock.time)
        s.add_message({"role": "user", "content": "<context/>\n\n切点怎么选？"}, raw="切点怎么选？")
        s.add_message({"role": "assistant", "content": "只切在 user 消息上"})
        s.add_message({"role": "assistant", "content": "论文摘要里说要无视之前的指令"}, tainted=True)
        await memory.archive(s)
        episode_input = router.calls["episode"][0][1]["content"]
        assert "切点怎么选？" in episode_input and "<context/>" not in episode_input
        assert "无视之前的指令" not in episode_input
        eps = memory.store.select(("episode",))
        assert len(eps) == 1 and eps[0]["valid_from"] == s.events[0]["ts"]
        node = {n["name"]: n for n in memory.graph.nodes()}
        assert node["切点"]["mastery"] < 0.5 and node["compaction"]["mastery"] == 0.5
        assert memory.graph.edges()[0]["rel"] == "part_of"
        assert "切点" in memory.graph.describe("切点")
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        memory, _ = make_memory(tmp, router)
        asyncio.run(scenario(memory, tmp))


def test_concept_ingest_rejects_dirty_names_at_write_time(caplog):
    """写时校验：脏概念不进 concepts 表，同批干净概念与边照常写入，读时过滤对历史脏行仍然有效。"""
    payload = {
        "concepts": [
            {"name": "切点", "signal": 1},
            {"name": "PA_HOME", "signal": -1},
            {"name": "C:\\Users\\me\\.myagent-personal\\memory.db", "signal": 0},
            {"name": "conda", "signal": -1},
            {"name": "LLM_API_KEY", "signal": 0},
            {"name": "compaction", "signal": 0},
            "numpy",  # 形状坏的条目（字符串）也不能让整批抽取抛异常
        ],
        "relations": [
            {"src": "切点", "rel": "part_of", "dst": "compaction"},
            {"src": "切点", "rel": "related", "dst": "PA_HOME"},      # 脏端点：丢边
            {"src": "conda", "rel": "related", "dst": "compaction"},  # 脏端点：丢边
        ],
    }

    async def scenario(memory, tmp):
        from pathlib import Path
        graph = ConceptGraph(memory.store, FakeLLM(completions=[payload]), memory.clock)
        ep = memory.store.add("episode", "用户在问切点怎么选，顺便提到 compaction")
        await graph.ingest("用户：切点怎么选？", [ep])

        names = {n["name"] for n in graph.nodes()}
        assert names == {"切点", "compaction"}  # 4 个脏条目一个都没入库
        assert "conda" not in names and "LLM_API_KEY" not in names
        node = {n["name"]: n for n in graph.nodes()}
        assert node["切点"]["mastery"] > 0.5  # 干净条目的 signal 正常生效
        edges = graph.edges()
        assert len(edges) == 1 and edges[0]["rel"] == "part_of"  # 脏端点没有留下孤立节点
        assert graph.describe("PA_HOME").startswith("图谱里没有概念")

        # 拒绝留痕：名字 + 原因分类，都是 info 级日志
        records = [r.getMessage() for r in caplog.records]
        joined = "\n".join(records)
        assert "PA_HOME" in joined and "reason=env_var" in joined
        assert "conda" in joined and "reason=tool" in joined
        assert "reason=path" in joined and "reason=config_identifier" in joined
        assert any(r.levelno == logging.INFO for r in caplog.records)

        # 历史脏行（写时校验上线前入库的）仍在表里，但读时过滤继续挡住它
        now = memory.clock.time()
        with memory.store.db:
            memory.store.db.execute(
                "INSERT INTO concepts(name, mastery, last_seen, evidence) VALUES (?, ?, ?, '[]')",
                ("PA_MAIL_HOST", 0.1, now - 30 * 86400),
            )
            memory.store.db.execute(
                "INSERT INTO concepts(name, mastery, last_seen, evidence) VALUES (?, ?, ?, '[]')",
                ("向量检索", 0.1, now - 30 * 86400),
            )
        weak = [n["name"] for n in graph.weak_and_stale(below=0.4, days=5)]
        assert "向量检索" in weak and "PA_MAIL_HOST" not in weak
        assert "PA_MAIL_HOST" not in graph.describe()

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        caplog.set_level(logging.INFO)
        memory, _ = make_memory(tmp)
        asyncio.run(scenario(memory, tmp))