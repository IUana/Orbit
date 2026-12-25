"""D74 M2：事实带核对过的原话、召回日志对上轮次、否认推断后挡住同类结论、两个新指标。全部离线。"""
import asyncio
import json
import sqlite3
import tempfile

from helpers import Router, call, make_gateway, make_memory, say
from myagent.personal import commands
from myagent.personal.memory import denials
from myagent.personal.metrics import compute_metrics


def _add(memory, kind, texts, importance=5, source=None):
    async def run():
        vecs = await memory.embedder.embed(texts)
        return [memory.store.add(kind, t, vec=v, importance=importance, source=source or {}) for t, v in zip(texts, vecs)]
    return asyncio.run(run())


def _source(memory, text):
    row = memory.store.db.execute("SELECT source FROM memories WHERE text = ? AND valid_to IS NULL", (text,)).fetchone()
    return json.loads(row["source"])


def test_fact_quote_is_verified_against_user_words():
    secret = "sk-" + "QuoteSecretLeak1234567890"
    router = Router(extract=[{"facts": [
        {"text": "用户用 conda 管理 Python 环境", "importance": 6, "quote": "我平时用 Conda，管理 python 环境"},  # 标点大小写不同也算
        {"text": "用户在准备 CCS 投稿", "importance": 7, "quote": "我在准备 CCS 的投稿"},                  # 编的：原话里没有
        {"text": "用户的密钥放在环境变量里", "importance": 5, "quote": f"key 是 {secret}"},               # 原话里有密钥：不存原话
        {"text": "用户周五要交报告", "importance": 6},                                                  # 没给 quote
    ]}])
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, llm, memory, _, _ = make_gateway(tmp, [{"content": "好的"}], router)
        asyncio.run(say(gw, f"我平时用 conda 管理 python 环境，CCS 投稿也在准备。key 是 {secret}，周五交报告"))
        src = _source(memory, "用户用 conda 管理 Python 环境")
        assert src["qv"] == 1 and src["quote"] == "我平时用 Conda，管理 python 环境" and src["origin"] == "owner"
        assert "quote" not in _source(memory, "用户在准备 CCS 投稿")
        assert "quote" not in _source(memory, "用户的密钥放在环境变量里")
        assert "quote" not in _source(memory, "用户周五要交报告") and _source(memory, "用户周五要交报告")["qv"] == 1
        raw = memory.store.db.execute("SELECT group_concat(source) FROM memories").fetchone()[0]
        assert secret not in raw
        m = compute_metrics(memory.store.db, since=0, until=memory.store.clock.time() + 1)
        assert m["fact_quotes"] == {"checked": 4, "quoted": 1} and m["quote_coverage"] == 0.25


def test_recalls_know_session_turn_and_source():
    script = [{"content": None, "tool_calls": [call("1", "memory_search", query="conda")]}, {"content": "你用 conda"}]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, llm, memory, _, _ = make_gateway(tmp, script, approvals=["y"])
        _add(memory, "fact", ["用户用 conda 管理 Python 环境"])
        asyncio.run(say(gw, "我用什么管理 python 环境？"))
        rows = memory.store.db.execute("SELECT session, turn, via FROM recalls ORDER BY id").fetchall()
        assert [r["via"] for r in rows] == ["recall", "tool"]
        events = gw.main.session.events
        for r in rows:
            assert r["session"] == gw.main.session.path.name
            assert events[r["turn"]].get("raw") == "我用什么管理 python 环境？"      # turn 指向这一轮的用户消息


def test_denied_inference_blocks_paraphrase_but_not_others(tmp_path):
    memory, _ = make_memory(tmp_path)
    store = memory.store
    rid, = _add(memory, "reflection", ["用户习惯在深夜工作 效率最高"])
    fid, = _add(memory, "fact", ["用户用 conda"])
    try:
        asyncio.run(denials.deny(store, memory.embedder, fid))
        raise AssertionError("事实不能否认")
    except ValueError as e:
        assert "推断" in str(e)
    d = asyncio.run(denials.deny(store, memory.embedder, rid, reason="我其实早睡"))
    assert d["memory_id"] == rid and store.get(rid)["valid_to"] is not None
    vec = asyncio.run(memory.embedder.embed(["用户习惯在深夜工作，效率最高"]))[0]
    assert denials.check(store, "用户习惯在深夜工作，效率最高", vec, actor="reflection")
    other = asyncio.run(memory.embedder.embed(["用户每周和导师开组会"]))[0]
    assert not denials.check(store, "用户每周和导师开组会", other, actor="reflection")
    assert denials.list_denials(store)[0]["hits"] == 1
    ops = [e["op"] for e in store.events(20)]
    assert "DENY" in ops and ops.count("DENIED") == 1
    m = compute_metrics(store.db, since=0, until=store.clock.time() + 1)
    assert m["denials"] == {"new": 1, "blocked": 1}
    assert denials.retract(store, rid) == 1 and denials.blocked_by(store, vec) is None


def test_reflection_and_dream_skip_denied_conclusions(tmp_path):
    denied = "用户习惯在深夜工作 效率最高"
    router = Router(
        questions=[{"questions": ["q1"]}],
        insights=[{"insights": [{"text": denied, "evidence": [0]}, {"text": "用户每周推进一次评测", "evidence": [0]}]}],
        dream=[lambda msgs: {"ops": [
            {"block": "user_profile", "op": "add", "text": denied, "reason": "r", "evidence": [_first_fact(msgs)]},
            {"block": "user_profile", "op": "add", "text": "用户偏好离线测试", "reason": "r", "evidence": [_first_fact(msgs)]}]}],
    )
    memory, _ = make_memory(tmp_path, router)
    rid, = _add(memory, "reflection", [denied])
    asyncio.run(denials.deny(memory.store, memory.embedder, rid))
    _add(memory, "fact", [f"用户本周第{i}次推进评测" for i in range(6)], importance=7, source={"origin": "owner"})
    memory.store.kv_set("reflect_cursor", rid)
    ids = asyncio.run(memory.reflect())
    texts = [memory.store.get(i)["text"] for i in ids]
    assert texts == ["用户每周推进一次评测"]
    proposal = asyncio.run(memory.dream(force=True))
    assert [op["text"] for op in proposal["ops"]] == ["用户偏好离线测试"]
    assert [e["new_text"] for e in memory.store.events(50) if e["op"] == "DENIED"] == [denied, denied]


def _first_fact(msgs):
    import re
    return int(re.findall(r"#(\d+)\s+\[fact\]", msgs[0]["content"])[0])


def test_memory_deny_command_and_enable_retracts():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        gw, _, memory, _, _ = make_gateway(tmp, [])
        rid, = _add(memory, "reflection", ["用户对强化学习兴趣不大"])
        fid, = _add(memory, "fact", ["用户用 conda"])
        assert "只有推断" in asyncio.run(commands.memory(gw, f"deny f{fid}"))
        out = asyncio.run(commands.memory(gw, f"deny r{rid}"))
        assert "已否认" in out and memory.store.get(rid)["valid_to"] is not None
        assert "已经否认过" in asyncio.run(commands.memory(gw, f"deny {rid}"))
        asyncio.run(commands.memory(gw, f"enable {rid}"))
        assert memory.store.get(rid)["valid_to"] is None and denials.list_denials(memory.store) == []


def test_old_recalls_table_is_migrated(tmp_path):
    from myagent.personal.clock import Clock
    from myagent.personal.memory.store import MemoryStore
    db = sqlite3.connect(tmp_path / "old.db")
    db.execute("CREATE TABLE recalls(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, query TEXT NOT NULL,"
               " results TEXT NOT NULL)")
    db.execute("INSERT INTO recalls(ts, query, results) VALUES (1, 'q', '[]')")
    db.commit()
    db.close()
    store = MemoryStore(tmp_path / "old.db", Clock())
    cols = {r["name"] for r in store.db.execute("PRAGMA table_info(recalls)")}
    assert {"session", "turn", "via", "space"} <= cols
    store.log_recall("q2", [], None)        # 不在 run 里：session / turn 为空
    row = store.db.execute("SELECT session, turn, via FROM recalls ORDER BY id DESC").fetchone()
    assert (row["session"], row["turn"], row["via"]) == (None, None, "recall")


# ---------------- M4：对话里的“本轮参考了 N 条记忆” ----------------
def test_history_turns_refs_and_memory_refs_request():
    from myagent.personal.channels import FakeChannel

    class RefsChannel(FakeChannel):
        def __init__(self, *a, **kw):
            super().__init__(*a, **kw)
            self.refs = []

        async def send_refs(self, session, turn, count):
            self.refs.append((session, turn, count))

    script = [{"content": "你用 conda"}, {"content": "好的"}]
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        ch = RefsChannel("fake")
        gw, llm, memory, _, _ = make_gateway(tmp, script, channels={"fake": ch})
        fid, = _add(memory, "fact", ["用户用 conda 管理 Python 环境"])
        asyncio.run(say(gw, "我用什么管理 python 环境？"))
        session = gw.main.session.path.name
        assert len(ch.refs) == 1 and ch.refs[0][0] == session and ch.refs[0][2] == {"count": 1, "study": 1}      # 各来自哪边（D79）
        turn = ch.refs[0][1]
        hist = asyncio.run(gw.request({"type": "history"}))
        user, ai = [x for x in hist["items"] if x["role"] in ("user", "assistant")][:2]
        assert user["turn"] == ai["turn"] == turn and ai["refs"] == {"count": 1, "study": 1} and "refs" not in user
        res = asyncio.run(gw.request({"type": "memory_refs", "turn": turn, "req": 2}))
        assert res["req"] == 2 and [(x["id"], x["state"], x["via"]) for x in res["items"]] == [(fid, "active", ["recall"])]
        assert res["items"][0]["text"] == "用户用 conda 管理 Python 环境"
        # 改写后显示现状并标“改写过”；忘掉后不再给文本
        asyncio.run(commands.memory(gw, f"edit {fid} 用户用 uv 管理环境"))
        assert asyncio.run(gw.request({"type": "memory_refs", "turn": turn}))["items"][0]["state"] == "superseded"
        asyncio.run(commands.memory(gw, f"forget {fid}"))
        item = asyncio.run(gw.request({"type": "memory_refs", "turn": turn}))["items"][0]
        assert item == {"id": fid, "state": "forgotten", "text": None, "via": ["recall"]}
        assert asyncio.run(gw.request({"type": "memory_refs", "turn": 0, "session": "../x.jsonl"}))["type"] == "error"
        # 下一轮参考的是改写后的新版本（忘掉的只是旧版本）
        asyncio.run(say(gw, "谢谢"))
        assert len(ch.refs) == 2 and ch.refs[1][1] > turn
        items = asyncio.run(gw.request({"type": "memory_refs", "turn": ch.refs[1][1]}))["items"]
        assert [x["text"] for x in items] == ["用户用 uv 管理环境"]


def test_refs_only_on_last_reply_of_turn():
    from myagent.personal.history import items
    ev = [{"type": "message", "ts": 1, "raw": "hi", "message": {"role": "user", "content": "hi"}},
          {"type": "message", "ts": 2, "message": {"role": "assistant", "content": "先说一句", "tool_calls": [
              {"id": "1", "function": {"name": "memory_search", "arguments": "{}"}}]}},
          {"type": "message", "ts": 3, "message": {"role": "tool", "content": "x"}},
          {"type": "message", "ts": 4, "message": {"role": "assistant", "content": "最终回答"}}]
    out = items(ev, {0: 3})
    assert [x.get("refs") for x in out] == [None, None, 3] and out[1]["turn"] == 0


def test_forget_scrubs_recall_snapshots_and_denials(tmp_path):
    memory, _ = make_memory(tmp_path)
    store = memory.store
    rid, keep = _add(memory, "reflection", ["用户习惯深夜写代码", "用户喜欢离线测试"])
    store.log_recall("q", [{"id": rid, "text": "用户习惯深夜写代码"}, {"id": keep, "text": "用户喜欢离线测试"}])
    asyncio.run(denials.deny(store, memory.embedder, rid))
    store.forget(rid)
    raw = store.db.execute("SELECT group_concat(results) FROM recalls").fetchone()[0]
    assert "深夜" not in raw and "用户喜欢离线测试" in raw
    assert denials.list_denials(store) == []
